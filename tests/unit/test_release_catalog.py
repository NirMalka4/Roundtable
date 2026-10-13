from __future__ import annotations

import shutil
import subprocess
import sys
import tarfile
from importlib.metadata import Distribution, PackageNotFoundError
from pathlib import Path
from zipfile import ZipFile

import pytest

from roundtable import copilot_plugin, release_catalog, updater

_NOTES = """# Changelog
## [Unreleased]
- Not published.
## [v9.0.0] - 2026-10-01
### Added
- Not on the selected feed.
## [v1.10.0] - 2026-09-01
### Changed
- **Read** [release notes](https://example.com/notes) with `rt update list`
  from the latest wheel.
- Keep _existing_ commands.
### Fixed
- Repair ~~stale~~ metadata.
## [1.2.0] - 2026-08-01
### Fixed
- Preserve command output.
## [v1.1.0]
No bullet entries.
"""


def _wheel(
    root: Path,
    *,
    version: str = "1.10.0",
    notes: str = _NOTES,
    member: str | None = None,
    metadata: str | None = None,
) -> Path:
    path = root / f"roundtable-{version}-py3-none-any.whl"
    with ZipFile(path, "w") as wheel:
        wheel.writestr(
            f"roundtable-{version}.dist-info/METADATA",
            metadata if metadata is not None else f"Name: roundtable\nVersion: {version}\n",
        )
        wheel.writestr(
            member
            if member is not None
            else f"roundtable-{version}.data/data/share/roundtable/CHANGELOG.md",
            notes,
        )
    return path


def _download(monkeypatch: pytest.MonkeyPatch, wheel: Path) -> list[Path]:
    destinations: list[Path] = []

    def download(source: str, version: str, destination: Path, *, automatic: bool) -> Path:
        assert source == "https://updates.example.com/simple/"
        assert version == "1.10.0"
        assert automatic is True
        destinations.append(destination)
        target = destination / wheel.name
        shutil.copyfile(wheel, target)
        return target

    # The parent owns this API and may add it after the catalog tests are written.
    monkeypatch.setattr(updater, "download_wheel", download, raising=False)
    return destinations


def _installed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, notes: bytes | None) -> None:
    site = tmp_path / "site"
    metadata = site / "roundtable-1.2.0.dist-info"
    metadata.mkdir(parents=True)
    (metadata / "METADATA").write_text("Name: roundtable\nVersion: 1.2.0\n", encoding="utf-8")
    (metadata / "RECORD").write_text(
        "../share/roundtable/CHANGELOG.md,,\n" if notes is not None else "",
        encoding="utf-8",
    )
    if notes is not None:
        data = tmp_path / "share" / "roundtable"
        data.mkdir(parents=True)
        (data / "CHANGELOG.md").write_bytes(notes)
    distribution = Distribution.at(metadata)
    monkeypatch.setattr(release_catalog.Distribution, "from_name", lambda name: distribution)


def test_parse_released_sections_and_collapse_markdown() -> None:
    assert release_catalog.parse_release_notes(_NOTES) == {
        "9.0.0": "Not on the selected feed.",
        "1.10.0": "Read release notes with rt update list from the latest wheel. (+2 more)",
        "1.2.0": "Preserve command output.",
    }


@pytest.mark.parametrize(
    "notes",
    [
        "",
        "## [Unreleased]\n- Future work.",
        "## [v1.0.0rc1]\n- Prerelease.",
        "## [v1.0.0+dev]\n- Development.",
        "## [v1.0]\n- Not stable.",
        "## Other project\n- Unrelated.",
        "## [v1.0.0]\nNo entries.",
        "    ## [v1.0.0]\n    - Indented example.",
        "```markdown\n## [v1.0.0]\n- Fenced example.\n```",
    ],
)
def test_unreleased_invalid_and_empty_sections_have_no_description(notes: str) -> None:
    assert release_catalog.parse_release_notes(notes) == {}


def test_meaningful_first_bullet_and_top_level_additional_count() -> None:
    notes = """## [v1.0.0]
### Added
- ** **
- ![Ship](image.png) __verified__ <b>updates</b> &amp; preserve file_name.
  - Ignore nested detail.
- Read [the guide][install].
```text
- Not an entry.
```
## [Unreleased]
- Not counted.
"""
    assert release_catalog.parse_release_notes(notes) == {
        "1.0.0": "Ship verified updates & preserve file_name. (+1 more)"
    }


def test_lazy_wrapped_bullets_and_control_characters_are_one_plain_line() -> None:
    assert release_catalog.parse_release_notes(
        "## [v1.0.0]\n- Use `rt`\nwith wrapped\x00lines &amp; safe output.\n"
    ) == {"1.0.0": "Use rt with wrapped lines & safe output."}


def test_inline_code_keeps_meaningful_syntax_while_removing_presentation() -> None:
    assert release_catalog.parse_release_notes(
        "## [v1.0.0]\n- **Preserve** `HEAD~1`, `*.py`, `**/file_*`, and file_name.\n"
    ) == {"1.0.0": "Preserve HEAD~1, *.py, **/file_*, and file_name."}


@pytest.mark.parametrize("length", [159, 160, 161, 10000])
@pytest.mark.parametrize("extra", [0, 1, 12])
def test_description_output_satisfies_exact_bound_and_additional_count(length, extra):
    suffix = f" (+{extra} more)" if extra else ""
    bullet = "x" * length
    notes = f"## [v1.0.0]\n- {bullet}\n" + "- Additional.\n" * extra
    budget = 160 - len(suffix)
    expected = bullet if length <= budget else bullet[: budget - 1] + "…"

    result = release_catalog.parse_release_notes(notes)

    assert result == {"1.0.0": expected + suffix}
    assert len(result["1.0.0"]) <= 160


@pytest.mark.parametrize("available", [True, False])
def test_metadata_acquisition_failure_preserves_available_notes(monkeypatch, tmp_path, available):
    def fail(*args, **kwargs):
        raise updater.UpdateError("authentication failure: secret-token")

    monkeypatch.setattr(updater, "download_wheel", fail)
    _installed(monkeypatch, tmp_path, _NOTES.encode() if available else None)

    notes, warning = release_catalog.load_release_notes("configured source", "1.10.0")

    assert notes == (_NOTES if available else "")
    assert warning == (
        "could not download the latest release metadata; "
        + (
            "using installed packaged CHANGELOG.md (notes may be incomplete)."
            if available
            else "no installed packaged CHANGELOG.md is available."
        )
    )


def test_rows_filter_unpublished_versions_sort_numerically_deduplicate_and_mark() -> None:
    assert release_catalog.version_rows(
        ["1.2.0", "1.10.0", "1.2.0", "1.1.0", "1.0.0rc1", "nonsense"],
        notes=_NOTES,
        current="1.2.0",
        pinned="1.1.0",
    ) == [
        {
            "version": "1.10.0",
            "description": "Read release notes with rt update list from the latest wheel. (+2 more)",
            "installed": False,
            "latest": True,
            "pinned": False,
        },
        {
            "version": "1.2.0",
            "description": "Preserve command output.",
            "installed": True,
            "latest": False,
            "pinned": False,
        },
        {
            "version": "1.1.0",
            "description": "release notes unavailable",
            "installed": False,
            "latest": False,
            "pinned": True,
        },
    ]


def test_rows_mark_one_version_with_all_markers_and_explicit_missing_notes() -> None:
    assert release_catalog.version_rows(["1.0.0"], notes="", current="1.0.0", pinned="1.0.0") == [
        {
            "version": "1.0.0",
            "description": "release notes unavailable",
            "installed": True,
            "latest": True,
            "pinned": True,
        }
    ]
    assert release_catalog.version_rows([], notes=_NOTES, current="1.2.0") == []


def test_download_reads_authoritative_member_without_extracting_and_cleans_temp(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wheel = _wheel(tmp_path)
    with ZipFile(wheel, "a") as archive:
        archive.writestr("../../do-not-extract.txt", "not release metadata")
        archive.writestr("roundtable/CHANGELOG.md", "not authoritative")
    destinations = _download(monkeypatch, wheel)

    assert release_catalog.load_release_notes("https://updates.example.com/simple/", "1.10.0") == (
        _NOTES,
        None,
    )
    assert len(destinations) == 1
    assert not destinations[0].exists()
    assert sorted(path.name for path in tmp_path.iterdir()) == [wheel.name]


@pytest.mark.parametrize(
    "member",
    [
        "CHANGELOG.md",
        "roundtable/CHANGELOG.md",
        "other-1.10.0.data/data/share/roundtable/CHANGELOG.md",
        "roundtable-1.2.0.data/data/share/roundtable/CHANGELOG.md",
        "roundtable-1.10.0.data/data/share/roundtable/../roundtable/CHANGELOG.md",
    ],
)
def test_wrong_changelog_path_does_not_supply_notes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, member: str
) -> None:
    _download(monkeypatch, _wheel(tmp_path, member=member))
    _installed(monkeypatch, tmp_path, None)

    assert release_catalog.load_release_notes("https://updates.example.com/simple/", "1.10.0") == (
        "",
        "the latest wheel's release metadata is unavailable or invalid; "
        "no installed packaged CHANGELOG.md is available.",
    )


@pytest.mark.parametrize(
    "name", ["another-1.10.0-py3-none-any.whl", "roundtable-1.2.0-py3-none-any.whl"]
)
def test_wrong_artifact_name_does_not_supply_notes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, name: str
) -> None:
    wheel = _wheel(tmp_path).rename(tmp_path / name)
    _download(monkeypatch, wheel)
    _installed(monkeypatch, tmp_path, None)

    assert release_catalog.load_release_notes("https://updates.example.com/simple/", "1.10.0") == (
        "",
        "the latest wheel's release metadata is unavailable or invalid; "
        "no installed packaged CHANGELOG.md is available.",
    )


def test_exact_read_bound_is_accepted(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    notes = "x" * (1024 * 1024)
    _download(monkeypatch, _wheel(tmp_path, notes=notes))

    assert release_catalog.load_release_notes("https://updates.example.com/simple/", "1.10.0") == (
        notes,
        None,
    )


@pytest.mark.parametrize(
    "metadata",
    [
        "Name: another-package\nVersion: 1.10.0\n",
        "Name: roundtable\nVersion: 1.2.0\n",
        "Name: roundtable\nVersion: 1.10.0\nVersion: 1.2.0\n",
        "Name: roundtable\nVersion: 1.10.0\n" + "x" * (64 * 1024),
    ],
    ids=["wrong-name", "wrong-version", "duplicate-version", "oversized"],
)
def test_wrong_or_oversized_distribution_metadata_uses_installed_notes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, metadata: str
) -> None:
    _download(monkeypatch, _wheel(tmp_path, metadata=metadata))
    _installed(monkeypatch, tmp_path, _NOTES.encode())

    assert release_catalog.load_release_notes("https://updates.example.com/simple/", "1.10.0") == (
        _NOTES,
        "the latest wheel's release metadata is unavailable or invalid; "
        "using installed packaged CHANGELOG.md (notes may be incomplete).",
    )


@pytest.mark.parametrize("defect", ["bad zip", "oversized notes", "invalid encoding", "duplicate"])
def test_invalid_artifacts_use_bounded_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, defect: str
) -> None:
    wheel = _wheel(tmp_path, notes="x" * (1024 * 1024 + 1) if defect == "oversized notes" else "")
    if defect == "bad zip":
        wheel.write_bytes(b"not a wheel")
    elif defect in {"invalid encoding", "duplicate"}:
        member = "roundtable-1.10.0.data/data/share/roundtable/CHANGELOG.md"
        if defect == "invalid encoding":
            with ZipFile(wheel, "w") as archive:
                archive.writestr(
                    "roundtable-1.10.0.dist-info/METADATA", "Name: roundtable\nVersion: 1.10.0\n"
                )
                archive.writestr(member, b"\xff")
        else:
            with ZipFile(wheel, "a") as archive, pytest.warns(UserWarning, match="Duplicate name"):
                archive.writestr(member, "ambiguous")
    _download(monkeypatch, wheel)
    _installed(monkeypatch, tmp_path, _NOTES.encode())

    assert release_catalog.load_release_notes("https://updates.example.com/simple/", "1.10.0") == (
        _NOTES,
        "the latest wheel's release metadata is unavailable or invalid; "
        "using installed packaged CHANGELOG.md (notes may be incomplete).",
    )


@pytest.mark.parametrize(
    "notes", [b"\xff", b"x" * (1024 * 1024 + 1)], ids=["invalid-encoding", "oversized"]
)
def test_unusable_installed_metadata_is_not_reported_as_fallback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, notes: bytes
) -> None:
    _installed(monkeypatch, tmp_path, notes)

    def fail(*args: object, **kwargs: object) -> Path:
        raise updater.UpdateError("offline")

    monkeypatch.setattr(updater, "download_wheel", fail, raising=False)
    assert release_catalog.load_release_notes("configured source", "1.10.0") == (
        "",
        "could not download the latest release metadata; "
        "no installed packaged CHANGELOG.md is available.",
    )


def test_no_installed_distribution_returns_empty_notes_and_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def absent(name: str) -> Distribution:
        raise PackageNotFoundError(name)

    monkeypatch.setattr(release_catalog.Distribution, "from_name", absent)
    assert release_catalog.load_release_notes("configured source", "invalid version") == (
        "",
        "the latest wheel's release metadata is unavailable or invalid; "
        "no installed packaged CHANGELOG.md is available.",
    )


def test_setuptools_wheel_and_sdist_include_authoritative_release_assets(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    root = Path(__file__).resolve().parents[2]
    project = tmp_path / "project"
    project.mkdir()
    for name in ("pyproject.toml", "README.md", "CHANGELOG.md"):
        shutil.copyfile(root / name, project / name)
    shutil.copytree(
        root / "roundtable", project / "roundtable", ignore=shutil.ignore_patterns("__pycache__")
    )
    shutil.copytree(root / ".github" / "plugin", project / ".github" / "plugin")
    shutil.copytree(root / "plugins", project / "plugins")
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "from setuptools.build_meta import build_wheel, build_sdist; "
            "build_wheel('dist'); build_sdist('dist')",
        ],
        cwd=project,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    wheel = next((project / "dist").glob("*.whl"))
    version = wheel.name.split("-")[1]
    expected = (root / "CHANGELOG.md").read_text(encoding="utf-8")
    expected_plugin = copilot_plugin.packaged_marketplace()
    assert copilot_plugin.wheel_marketplace(wheel) == expected_plugin

    def download(source: str, latest: str, destination: Path, **kwargs: object) -> Path:
        target = destination / wheel.name
        shutil.copyfile(wheel, target)
        return target

    monkeypatch.setattr(updater, "download_wheel", download, raising=False)
    assert release_catalog.load_release_notes("offline artifact", version) == (expected, None)
    with tarfile.open(next((project / "dist").glob("*.tar.gz"))) as archive:
        changelog = archive.extractfile(f"roundtable-{version}/CHANGELOG.md")
        assert changelog is not None
        assert changelog.read().decode("utf-8") == expected
        for relative, source in expected_plugin.items():
            member = archive.extractfile(f"roundtable-{version}/{relative.as_posix()}")
            assert member is not None
            assert member.read().decode("utf-8").replace("\r\n", "\n") == source
