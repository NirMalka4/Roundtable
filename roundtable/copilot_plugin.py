"""Materialize and validate Roundtable's user-scoped Copilot plugin."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sysconfig
import uuid
import zipfile
from pathlib import Path
from typing import Any

from ._update_support import state_directory

PLUGIN_NAME = "roundtable"
MARKETPLACE_NAME = "roundtable-local"
PLUGIN_VERSION = "1.0.0"
MIN_MANAGED_VERSION = "4.9.0"
SKILL_NAMES = ("roundtable-review", "roundtable-evaluation-pr")

PLUGIN_SCHEMA = "https://agent-plugins.org/schemas/1.0.0/plugin.schema.json"
MARKETPLACE_MANIFEST = Path(".github/plugin/marketplace.json")
PLUGIN_MANIFEST = Path("plugins/roundtable/plugin.json")
SKILL_FILES = {name: Path("plugins/roundtable/skills") / name / "SKILL.md" for name in SKILL_NAMES}
SOURCE_FILES = (MARKETPLACE_MANIFEST, PLUGIN_MANIFEST, *SKILL_FILES.values())

_DESCRIPTION = "Roundtable code-review and evaluation workflows"
_VERSION_RE = re.compile(r"^\d+\.\d+\.\d+$")
_MAX_PLUGIN_FILE_BYTES = 512 * 1024
_COPILOT_TIMEOUT_SECONDS = 60


def stable_marketplace_path() -> Path:
    return state_directory() / "copilot-marketplace"


def copilot_command() -> list[str]:
    executable = shutil.which("copilot")
    if not executable:
        raise RuntimeError("GitHub Copilot CLI is required to install Roundtable")
    return [str(Path(executable).resolve())]


def verify_copilot(command: list[str] | None = None) -> list[str]:
    resolved = list(command or copilot_command())
    _copilot_json([*resolved, "plugin", "marketplace", "list", "--json"])
    _copilot_json([*resolved, "plugin", "list", "--json"])
    return resolved


def register_plugin(
    root: Path,
    *,
    command: list[str] | None = None,
) -> dict[str, str]:
    descriptor = validate_marketplace(root)
    resolved = verify_copilot(command)
    added_marketplace = False
    installed_plugin = False
    enabled_plugin = False
    marketplaces = _copilot_json([*resolved, "plugin", "marketplace", "list", "--json"])
    marketplace = _named_row(marketplaces, MARKETPLACE_NAME)
    if marketplace is None:
        _run_copilot([*resolved, "plugin", "marketplace", "add", str(root.resolve())])
        added_marketplace = True
    elif _registration_path(marketplace.get("source")) != root.resolve():
        raise RuntimeError(
            f"Copilot marketplace {MARKETPLACE_NAME} is registered from another source"
        )

    try:
        plugins = _copilot_json([*resolved, "plugin", "list", "--json"])
        plugin = _named_row(plugins, PLUGIN_NAME)
        if plugin is None:
            _run_copilot([*resolved, "plugin", "install", f"{PLUGIN_NAME}@{MARKETPLACE_NAME}"])
            installed_plugin = True
        elif plugin.get("marketplace") != MARKETPLACE_NAME:
            raise RuntimeError(f"Copilot plugin {PLUGIN_NAME} is installed from another source")
        elif not plugin.get("enabled"):
            _run_copilot([*resolved, "plugin", "enable", PLUGIN_NAME])
            enabled_plugin = True

        verified = verify_registration(root, command=resolved)
        return {**descriptor, **verified, "copilotCommand": json.dumps(resolved)}
    except BaseException:
        if installed_plugin:
            _best_effort_copilot([*resolved, "plugin", "uninstall", PLUGIN_NAME])
        elif enabled_plugin:
            _best_effort_copilot([*resolved, "plugin", "disable", PLUGIN_NAME])
        if added_marketplace:
            _best_effort_copilot([*resolved, "plugin", "marketplace", "remove", MARKETPLACE_NAME])
        raise


def verify_registration(
    root: Path,
    *,
    command: list[str] | None = None,
) -> dict[str, str]:
    validate_marketplace(root)
    resolved = list(command or copilot_command())
    marketplaces = _copilot_json([*resolved, "plugin", "marketplace", "list", "--json"])
    marketplace = _named_row(marketplaces, MARKETPLACE_NAME)
    if marketplace is None or _registration_path(marketplace.get("source")) != root.resolve():
        raise RuntimeError("Roundtable Copilot marketplace registration is missing or incorrect")
    plugins = _copilot_json([*resolved, "plugin", "list", "--json"])
    plugin = _named_row(plugins, PLUGIN_NAME)
    if (
        plugin is None
        or plugin.get("marketplace") != MARKETPLACE_NAME
        or plugin.get("version") != PLUGIN_VERSION
        or plugin.get("enabled") is not True
        or plugin.get("source") != "live"
        or _registration_path(plugin.get("installedFrom")) != root.resolve()
    ):
        raise RuntimeError("Roundtable Copilot plugin registration failed verification")
    return {
        "copilotCommand": json.dumps(resolved),
        "registeredPath": str(root.resolve()),
    }


def unregister_plugin(
    root: Path,
    *,
    command: list[str] | None = None,
) -> None:
    resolved = verify_copilot(command)
    plugins = _copilot_json([*resolved, "plugin", "list", "--json"])
    plugin = _named_row(plugins, PLUGIN_NAME)
    if plugin is not None:
        if plugin.get("marketplace") != MARKETPLACE_NAME:
            raise RuntimeError(f"Copilot plugin {PLUGIN_NAME} is installed from another source")
        _run_copilot([*resolved, "plugin", "uninstall", PLUGIN_NAME])

    marketplaces = _copilot_json([*resolved, "plugin", "marketplace", "list", "--json"])
    marketplace = _named_row(marketplaces, MARKETPLACE_NAME)
    if marketplace is not None:
        if _registration_path(marketplace.get("source")) != root.resolve():
            raise RuntimeError(
                f"Copilot marketplace {MARKETPLACE_NAME} is registered from another source"
            )
        _run_copilot([*resolved, "plugin", "marketplace", "remove", MARKETPLACE_NAME])

    plugins = _copilot_json([*resolved, "plugin", "list", "--json"])
    marketplaces = _copilot_json([*resolved, "plugin", "marketplace", "list", "--json"])
    if _named_row(plugins, PLUGIN_NAME) or _named_row(marketplaces, MARKETPLACE_NAME):
        raise RuntimeError("Roundtable Copilot plugin or marketplace remains registered")


def packaged_marketplace_root() -> Path:
    checkout = Path(__file__).resolve().parents[1]
    if all((checkout / relative).is_file() for relative in SOURCE_FILES):
        return checkout
    installed = Path(sysconfig.get_path("data")) / "share" / "roundtable" / "copilot-marketplace"
    if all((installed / relative).is_file() for relative in SOURCE_FILES):
        return installed
    raise RuntimeError("packaged Roundtable Copilot marketplace is missing")


def packaged_marketplace() -> dict[Path, str]:
    root = packaged_marketplace_root()
    files = {relative: _read_source_file(root / relative) for relative in SOURCE_FILES}
    _validate_source_files(files)
    return files


def wheel_marketplace(wheel: Path) -> dict[Path, str]:
    try:
        with zipfile.ZipFile(wheel) as archive:
            files = _read_wheel_marketplace(archive)
    except (OSError, zipfile.BadZipFile) as err:
        raise RuntimeError(f"cannot read Roundtable plugin payload from {wheel}") from err
    _validate_source_files(files)
    return files


def stage_packaged_marketplace(
    destination: Path,
    *,
    version: str,
) -> dict[str, str]:
    return stage_marketplace(
        packaged_marketplace(),
        destination,
        version=version,
    )


def install_plugin(
    *,
    version: str,
    command: list[str] | None = None,
) -> dict[str, str]:
    root = stable_marketplace_path()
    root.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    operation = root.parent / "plugin-operations" / uuid.uuid4().hex
    staging = operation / "marketplace"
    backup = operation / "previous-marketplace"
    had_root = root.exists()
    if had_root:
        validate_marketplace(root)
    operation.mkdir(parents=True, exist_ok=False, mode=0o700)
    try:
        stage_packaged_marketplace(staging, version=version)
        if had_root:
            os.replace(root, backup)
        os.replace(staging, root)
        try:
            result = {**register_plugin(root, command=command), "version": version}
            verify_registration(root, command=command)
        except BaseException as error:
            try:
                if root.exists():
                    shutil.rmtree(root)
                if backup.exists():
                    os.replace(backup, root)
                if had_root:
                    register_plugin(root, command=command)
                else:
                    _best_effort_unregister(root, command)
            except BaseException as recovery_error:
                raise RuntimeError(
                    f"Copilot plugin installation failed and rollback was incomplete: "
                    f"{recovery_error}"
                ) from error
            raise
        return result
    finally:
        if operation.exists():
            shutil.rmtree(operation, ignore_errors=True)


def stage_wheel_marketplace(
    wheel: Path,
    destination: Path,
    *,
    version: str,
) -> dict[str, str]:
    return stage_marketplace(
        wheel_marketplace(wheel),
        destination,
        version=version,
    )


def stage_marketplace(
    files: dict[Path, str],
    destination: Path,
    *,
    version: str,
) -> dict[str, str]:
    _validate_version(version)
    _validate_source_files(files)
    if destination.exists() or destination.is_symlink():
        raise RuntimeError(f"plugin staging destination already exists: {destination}")

    for relative in SOURCE_FILES:
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        target.write_text(files[relative], encoding="utf-8", newline="\n")

    content_hash = _content_hash(destination)
    return {
        **validate_marketplace(destination, content_hash=content_hash),
        "version": version,
    }


def validate_marketplace(
    root: Path,
    *,
    content_hash: str | None = None,
) -> dict[str, str]:
    expected_files = set(SOURCE_FILES)
    actual_files = {
        path.relative_to(root)
        for path in root.rglob("*")
        if path.is_file() and not path.is_symlink()
    }
    if actual_files != expected_files:
        raise RuntimeError(
            f"Roundtable plugin tree is incomplete or contains unexpected files: {root}"
        )
    if any(path.is_symlink() for path in root.rglob("*")):
        raise RuntimeError(f"Roundtable plugin tree must not contain links: {root}")

    files = {relative: _read_source_file(root / relative) for relative in SOURCE_FILES}
    _validate_source_files(files)
    actual_hash = _content_hash(root)
    if content_hash is not None and actual_hash != content_hash:
        raise RuntimeError("Roundtable plugin content hash does not match managed ownership")
    return {
        "marketplace": MARKETPLACE_NAME,
        "plugin": PLUGIN_NAME,
        "path": str(root.resolve()),
        "contentHash": actual_hash,
    }


def _validate_manifests(
    marketplace: dict[str, Any],
    plugin: dict[str, Any],
) -> None:
    expected_marketplace = {
        "name": MARKETPLACE_NAME,
        "metadata": {"description": _DESCRIPTION, "version": PLUGIN_VERSION},
        "owner": {"name": "Roundtable"},
        "plugins": [
            {
                "name": PLUGIN_NAME,
                "description": _DESCRIPTION,
                "version": PLUGIN_VERSION,
                "source": f"./plugins/{PLUGIN_NAME}",
            }
        ],
    }
    expected_plugin = {
        "$schema": PLUGIN_SCHEMA,
        "name": PLUGIN_NAME,
        "version": PLUGIN_VERSION,
        "description": _DESCRIPTION,
        "skills": "skills/",
    }
    if marketplace != expected_marketplace:
        raise RuntimeError("Roundtable marketplace manifest is invalid")
    if plugin != expected_plugin:
        raise RuntimeError("Roundtable plugin manifest is invalid")


def _read_wheel_marketplace(archive: zipfile.ZipFile) -> dict[Path, str]:
    marker = "/share/roundtable/copilot-marketplace/"
    members: dict[Path, list[zipfile.ZipInfo]] = {}
    for member in archive.infolist():
        normalized = member.filename.replace("\\", "/")
        if member.is_dir() or marker not in normalized:
            continue
        if _unsafe_archive_name(member.filename) or _zipinfo_is_link(member):
            raise RuntimeError(f"unsafe Roundtable plugin wheel member: {member.filename}")
        relative = Path(normalized.split(marker, 1)[1])
        members.setdefault(relative, []).append(member)
    if set(members) != set(SOURCE_FILES) or any(len(items) != 1 for items in members.values()):
        raise RuntimeError("wheel must contain exactly one complete Roundtable plugin tree")

    files: dict[Path, str] = {}
    for relative, items in members.items():
        member = items[0]
        if member.file_size > _MAX_PLUGIN_FILE_BYTES:
            raise RuntimeError(f"Roundtable plugin wheel member is too large: {relative}")
        try:
            files[relative] = _normalize_text(archive.read(member).decode("utf-8"))
        except (KeyError, UnicodeError) as err:
            raise RuntimeError(f"cannot decode Roundtable plugin wheel member: {relative}") from err
    return files


def _read_source_file(path: Path) -> str:
    try:
        if path.stat().st_size > _MAX_PLUGIN_FILE_BYTES:
            raise RuntimeError(f"Roundtable plugin source is too large: {path}")
        source = path.read_text(encoding="utf-8")
    except OSError as err:
        raise RuntimeError(f"cannot read Roundtable plugin source: {path}") from err
    return _normalize_text(source)


def _validate_skill_text(source: str, *, expected_name: str) -> None:
    if not source.startswith("---\n") or f"\nname: {expected_name}\n" not in source:
        raise RuntimeError(f"Roundtable skill identity is invalid: {expected_name}")


def _validate_source_files(files: dict[Path, str]) -> None:
    if set(files) != set(SOURCE_FILES):
        raise RuntimeError(
            "plugin payload must contain exactly the authored Roundtable plugin tree"
        )
    marketplace = _parse_json_source(files[MARKETPLACE_MANIFEST], MARKETPLACE_MANIFEST)
    plugin = _parse_json_source(files[PLUGIN_MANIFEST], PLUGIN_MANIFEST)
    _validate_manifests(marketplace, plugin)
    for name, relative in SKILL_FILES.items():
        _validate_skill_text(files[relative], expected_name=name)


def _parse_json_source(source: str, relative: Path) -> dict[str, Any]:
    try:
        payload = json.loads(source)
    except ValueError as err:
        raise RuntimeError(f"Roundtable plugin manifest is invalid JSON: {relative}") from err
    if not isinstance(payload, dict):
        raise RuntimeError(f"Roundtable plugin manifest must be an object: {relative}")
    return payload


def _normalize_text(source: str) -> str:
    return source.replace("\r\n", "\n").replace("\r", "\n")


def _unsafe_archive_name(name: str) -> bool:
    normalized = name.replace("\\", "/")
    return (
        normalized.startswith("/")
        or re.match(r"^[A-Za-z]:", normalized) is not None
        or ".." in Path(normalized).parts
    )


def _zipinfo_is_link(member: zipfile.ZipInfo) -> bool:
    return stat.S_ISLNK(member.external_attr >> 16)


def _content_hash(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        relative = path.relative_to(root).as_posix()
        digest.update(relative.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _validate_version(version: str) -> None:
    if _VERSION_RE.fullmatch(version) is None:
        raise RuntimeError(f"invalid Roundtable plugin version: {version}")


def _command_text(command: list[str]) -> str:
    return subprocess.list2cmdline(command) if os.name == "nt" else shlex.join(command)


def _run_copilot(command: list[str]) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_COPILOT_TIMEOUT_SECONDS,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as err:
        raise RuntimeError(f"cannot run Copilot CLI: {_command_text(command)}") from err
    if result.returncode:
        output = (result.stdout + result.stderr).strip()
        raise RuntimeError(
            f"Copilot CLI failed ({result.returncode}): {_command_text(command)}"
            + (f"\n{output[:4000]}" if output else "")
        )
    return result


def _copilot_json(command: list[str]) -> list[dict[str, Any]]:
    result = _run_copilot(command)
    try:
        payload = json.loads(result.stdout)
    except ValueError as err:
        raise RuntimeError(f"Copilot CLI returned invalid JSON: {_command_text(command)}") from err
    if not isinstance(payload, list) or not all(isinstance(item, dict) for item in payload):
        raise RuntimeError(f"Copilot CLI returned an invalid list: {_command_text(command)}")
    return payload


def _named_row(rows: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    matches = [row for row in rows if row.get("name") == name]
    if len(matches) > 1:
        raise RuntimeError(f"Copilot CLI returned duplicate {name} registrations")
    return matches[0] if matches else None


def _registration_path(value: object) -> Path | None:
    if not isinstance(value, str) or not value.strip():
        return None
    rendered = value.strip()
    if rendered.lower().startswith("local:"):
        rendered = rendered.split(":", 1)[1].strip()
    try:
        return Path(rendered).expanduser().resolve()
    except OSError:
        return None


def _best_effort_copilot(command: list[str]) -> None:
    with contextlib.suppress(OSError, RuntimeError, subprocess.SubprocessError):
        _run_copilot(command)


def _best_effort_unregister(root: Path, command: list[str] | None) -> None:
    with contextlib.suppress(OSError, RuntimeError, subprocess.SubprocessError):
        unregister_plugin(root, command=command)
