"""External worker for verified Roundtable updates and uninstall."""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import time
import tomllib
import uuid
from datetime import UTC, datetime
from pathlib import Path

if __package__:
    from ._update_support import (
        FileLock,
        command_text,
        installation_directory,
        legacy_runtime_paths,
        legacy_skill_paths,
        legacy_skill_registry,
        noninteractive_environment,
        process_running,
        read_json,
        retained_output,
        sanitize,
        state_directory,
        write_json,
    )
else:
    from _update_support import (
        FileLock,
        command_text,
        installation_directory,
        legacy_runtime_paths,
        legacy_skill_paths,
        legacy_skill_registry,
        noninteractive_environment,
        process_running,
        read_json,
        retained_output,
        sanitize,
        state_directory,
        write_json,
    )

_WAIT_FOR_PARENT_SECONDS = 120.0
_GRACE_AFTER_EXIT_SECONDS = 0.5
_PLUGIN_NAME = "roundtable"
_MARKETPLACE_NAME = "roundtable-local"
_PLUGIN_VERSION = "1.0.0"
_PLUGIN_FILES = {
    Path(".github/plugin/marketplace.json"),
    Path("plugins/roundtable/plugin.json"),
    Path("plugins/roundtable/skills/roundtable-review/SKILL.md"),
    Path("plugins/roundtable/skills/roundtable-evaluation-pr/SKILL.md"),
}


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def wait_for_pid_exit(pid: int, timeout: float = _WAIT_FOR_PARENT_SECONDS) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if not process_running(pid):
            return
        time.sleep(0.2)
    raise TimeoutError(f"process {pid} did not exit within the update wait limit")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--request")
    parser.add_argument("--uninstall-tool")
    parser.add_argument("--manager-python")
    parser.add_argument("--tool-bin")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.uninstall_tool:
            return _tool_uninstall_main(args)
        if args.request:
            return _managed_main(Path(args.request))
        parser.error("supply --request or --uninstall-tool")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as err:
        label = "uninstall" if args.uninstall_tool else "update"
        print(f"{label}: {sanitize(str(err))}", file=sys.stderr)
        return 1


def _visible(request: dict) -> bool:
    return request.get("automatic") is not True


def _notice(log, message: str, *, visible: bool = True) -> None:
    text = f"[{_now()}] {sanitize(message)}\n"
    log.write(text)
    log.flush()
    if visible:
        with contextlib.suppress(OSError, ValueError):
            print(f"update: {sanitize(message)}", file=sys.stderr, flush=True)


def _run_command(
    command: list[str],
    log,
    *,
    env: dict[str, str] | None = None,
    visible: bool = True,
) -> int:
    _notice(log, f"running: {command_text(command)}", visible=visible)
    result = subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=900,
        env=env or noninteractive_environment(),
    )
    output = retained_output((result.stdout or "") + (result.stderr or ""))
    log.write(
        json.dumps(
            {"command": command_text(command), "returncode": result.returncode, "output": output},
            ensure_ascii=False,
        )
        + "\n"
    )
    log.flush()
    if result.returncode:
        _notice(log, f"exit {result.returncode}: {output['text']}", visible=visible)
    return result.returncode


def _phase(request: dict, state: str, **details) -> None:
    write_json(
        Path(request["status"]),
        {
            "schemaVersion": request["schemaVersion"],
            "operation": request.get("operation", "update"),
            "state": state,
            "stage": state,
            "currentVersion": request["currentVersion"],
            "version": request["version"],
            "source": request["source"],
            "sourceLayer": request.get("sourceLayer", ""),
            "log": request["log"],
            "time": _now(),
            **details,
        },
    )


def _validate_installation(request: dict) -> Path:
    owned = request["installation"]
    prefix = Path(owned["prefix"]).resolve()
    manager = Path(owned["managerPython"]).resolve()
    if prefix.name != "roundtable" or len(prefix.parts) < 3:
        raise RuntimeError(f"refusing replacement of unowned environment {prefix}")
    if not (prefix / "uv-receipt.toml").is_file() or not (prefix / "pyvenv.cfg").is_file():
        raise RuntimeError(f"uv ownership/virtual-environment evidence missing: {prefix}")
    if manager == prefix or prefix in manager.parents or not manager.is_file():
        raise RuntimeError("helper interpreter must survive environment replacement")
    if request.get("operation") != "uninstall" and not Path(request["wheel"]).is_file():
        raise RuntimeError("prepared wheel is missing")
    binaries = Path(owned["toolBin"]).resolve()
    if not binaries.is_dir() or binaries == prefix or prefix in binaries.parents:
        raise RuntimeError("tool executable directory must be outside the owned environment")
    plugin = owned.get("copilotPlugin")
    if plugin is None and request.get("legacyInstallation"):
        return prefix
    if not isinstance(plugin, dict):
        raise RuntimeError("managed Copilot plugin ownership is missing; rerun bootstrap")
    _validate_marketplace(
        Path(plugin["path"]),
        plugin,
        version=owned["version"],
    )
    return prefix


def _wait_for_invocations(directory: Path, *, timeout: float = 86400) -> None:
    deadline = time.monotonic() + timeout
    while True:
        active = False
        for lease in (directory / "active").glob("*.json"):
            record = read_json(lease)
            if record is None:
                continue
            if process_running(int(record["pid"])):
                active = True
            else:
                lease.unlink(missing_ok=True)
        if not active:
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(
                "other active Roundtable invocations did not exit; no files replaced"
            )
        time.sleep(0.2)


def _snapshot_aliases(request: dict) -> list[dict]:
    binaries = Path(request["installation"]["toolBin"])
    snapshots = []
    for name in ("roundtable", "rt"):
        path = binaries / (f"{name}.exe" if sys.platform == "win32" else name)
        snapshot = {"path": path, "mode": path.stat().st_mode}
        if path.is_symlink():
            snapshot["link"] = os.readlink(path)
        else:
            snapshot["content"] = path.read_bytes()
        snapshots.append(snapshot)
    return snapshots


def _replace_path(source: Path, destination: Path) -> None:
    for attempt in range(20):
        try:
            os.replace(source, destination)
            return
        except PermissionError:
            if sys.platform != "win32" or attempt == 19:
                raise
            time.sleep(0.05)


def _wait_for_replacement_files(request: dict, prefix: Path, *, timeout: float = 30) -> None:
    if sys.platform != "win32":
        return
    binaries = Path(request["installation"]["toolBin"])
    paths = [
        binaries / "roundtable.exe",
        binaries / "rt.exe",
        prefix / "Scripts" / "python.exe",
        prefix / "Scripts" / "roundtable.exe",
        prefix / "Scripts" / "rt.exe",
    ]
    deadline = time.monotonic() + timeout
    while True:
        try:
            _probe_replacement_files(paths)
            return
        except PermissionError as err:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Windows executable is still locked: {err.filename}") from err
            time.sleep(0.2)


def _probe_replacement_files(paths: list[Path]) -> None:
    for path in paths:
        if path.exists():
            with path.open("r+b"):
                pass


def _restore_aliases(snapshots: list[dict]) -> None:
    for item in snapshots:
        path = item["path"]
        temporary = path.with_name(f".{path.name}-rollback")
        temporary.unlink(missing_ok=True)
        if "link" in item:
            temporary.symlink_to(item["link"])
        else:
            temporary.write_bytes(item["content"])
            temporary.chmod(item["mode"])
        _replace_path(temporary, path)


def _runtime_python(prefix: Path) -> str:
    relative = "Scripts/python.exe" if sys.platform == "win32" else "bin/python"
    return str(prefix / relative)


def _verify_runtime(prefix: Path, version: str, log) -> None:
    result = subprocess.run(
        [_runtime_python(prefix), "-I", "-m", "roundtable.cli", "--version"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
        env=noninteractive_environment(),
    )
    if result.returncode or result.stdout.strip() != f"roundtable {version}":
        raise RuntimeError(
            f"runtime verification failed: {retained_output(result.stdout + result.stderr)}"
        )
    if _run_command(
        [_runtime_python(prefix), "-m", "pip", "check"],
        log,
        visible=False,
    ):
        raise RuntimeError("installed dependency verification failed")


def _verify_aliases(request: dict) -> None:
    binaries = Path(request["installation"]["toolBin"])
    for name in ("roundtable", "rt"):
        path = binaries / (f"{name}.exe" if sys.platform == "win32" else name)
        result = subprocess.run(
            [str(path), "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=30,
            env=noninteractive_environment(),
            cwd=str(binaries),
        )
        if result.returncode or result.stdout.strip() != f"roundtable {request['version']}":
            raise RuntimeError(
                f"updated alias {path} failed verification: "
                f"{retained_output(result.stdout + result.stderr)}"
            )


def _install_command(request: dict) -> tuple[list[str], dict[str, str]]:
    owned = request["installation"]
    environment = noninteractive_environment()
    environment["UV_TOOL_DIR"] = str(Path(owned["prefix"]).parent)
    environment["UV_TOOL_BIN_DIR"] = owned["toolBin"]
    if owned.get("dependencyIndex"):
        environment["UV_DEFAULT_INDEX"] = owned["dependencyIndex"]
    command = [
        owned["managerPython"],
        "-m",
        "uv",
        "tool",
        "install",
        "--force",
        "--python",
        owned["managerPython"],
    ]
    for requirement in ("pip", "keyring", "artifacts-keyring"):
        command.extend(("--with", requirement))
    command.append(request["wheel"])
    return command, environment


def _backup_runtime(prefix: Path, run: Path) -> Path:
    backup = run / "runtime-backup"
    if backup.exists():
        raise RuntimeError(f"runtime backup already exists: {backup}")
    shutil.copytree(prefix, backup, symlinks=True)
    return backup


def _restore_runtime(prefix: Path, backup: Path, snapshots: list[dict]) -> None:
    if prefix.exists():
        shutil.rmtree(prefix)
    shutil.copytree(backup, prefix, symlinks=True)
    _restore_aliases(snapshots)


def _plugin_files(root: Path) -> set[Path]:
    return {
        path.relative_to(root)
        for path in root.rglob("*")
        if path.is_file() and not path.is_symlink()
    }


def _validate_marketplace(
    root: Path,
    descriptor: dict,
    *,
    version: str,
) -> None:
    if _plugin_files(root) != _PLUGIN_FILES or any(path.is_symlink() for path in root.rglob("*")):
        raise RuntimeError(f"Roundtable plugin tree is invalid: {root}")
    content_hash = _plugin_content_hash(root)
    if descriptor.get("contentHash") != content_hash or descriptor.get("version") != version:
        raise RuntimeError("Roundtable plugin request descriptor does not match its payload")


def _plugin_content_hash(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        digest.update(path.relative_to(root).as_posix().encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _copy_marketplace(source: Path, destination: Path) -> None:
    for relative in sorted(_PLUGIN_FILES):
        target = destination / relative
        temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.update")
        target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            shutil.copyfile(source / relative, temporary)
            _replace_path(temporary, target)
        finally:
            temporary.unlink(missing_ok=True)


def _swap_marketplace(request: dict, run: Path) -> Path:
    owned = request["installation"]["copilotPlugin"]
    root = Path(owned["path"])
    staged = Path(request["plugin"]["path"])
    _validate_marketplace(
        root,
        owned,
        version=request["currentVersion"],
    )
    _validate_marketplace(
        staged,
        request["plugin"],
        version=request["version"],
    )
    backup = run / "marketplace-backup"
    if backup.exists():
        raise RuntimeError(f"marketplace backup already exists: {backup}")
    shutil.copytree(root, backup)
    try:
        _copy_marketplace(staged, root)
    except BaseException:
        _copy_marketplace(backup, root)
        raise
    _validate_marketplace(
        root,
        request["plugin"],
        version=request["version"],
    )
    return backup


def _restore_marketplace(request: dict, backup: Path, run: Path) -> None:
    if not backup.exists():
        return
    root = Path(request["installation"]["copilotPlugin"]["path"])
    _validate_marketplace(
        backup,
        request["installation"]["copilotPlugin"],
        version=request["currentVersion"],
    )
    _copy_marketplace(backup, root)
    _validate_marketplace(
        root,
        request["installation"]["copilotPlugin"],
        version=request["currentVersion"],
    )


def _remove_marketplace(request: dict, run: Path) -> Path:
    plugin = request["plugin"]
    root = Path(plugin["path"])
    _validate_marketplace(
        root,
        plugin,
        version=request["currentVersion"],
    )
    backup = run / "marketplace-backup"
    if backup.exists():
        raise RuntimeError(f"marketplace backup already exists: {backup}")
    shutil.copytree(root, backup)
    try:
        _remove_path(root)
    except BaseException:
        _copy_marketplace(backup, root)
        raise
    return backup


def _final_plugin(request: dict) -> dict:
    current = request["installation"]["copilotPlugin"]
    root = str(Path(current["path"]).resolve())
    return {
        **request["plugin"],
        "path": root,
        "registeredPath": root,
        "copilotCommand": current["copilotCommand"],
    }


def _finish_record(request: dict, *, installed: bool) -> None:
    directory = installation_directory(Path(request["installation"]["prefix"]))
    path = directory / "installation.json"
    record = (
        (read_json(path) or request["installation"]) if installed else dict(request["installation"])
    )
    if installed:
        record.update(
            version=request["version"],
            pin=request["desiredPin"],
            pinSource=request["source"] if request["desiredPin"] else None,
            copilotPlugin=_final_plugin(request),
        )
    record["pending"] = None
    record["lastOperation"] = {
        "status": request["status"],
        "log": request["log"],
        "automatic": request.get("automatic", False),
        "acknowledged": False,
    }
    write_json(path, record)


def _replace(request: dict, log, prefix: Path) -> None:
    if sys.platform == "win32":
        _phase(request, "waiting-for-files")
    _wait_for_replacement_files(request, prefix)
    run = Path(request["status"]).parent
    snapshots = _snapshot_aliases(request)
    runtime_backup = _backup_runtime(prefix, run)
    marketplace_backup = run / "marketplace-backup"
    try:
        _phase(request, "replacing")
        command, environment = _install_command(request)
        if _run_command(command, log, env=environment, visible=_visible(request)):
            raise RuntimeError("uv replacement failed; inspect the sanitized update log")
        _phase(request, "verifying-runtime")
        _verify_runtime(prefix, request["version"], log)
        _verify_aliases(request)
        _phase(request, "replacing-plugin")
        marketplace_backup = _swap_marketplace(request, run)
        _finish_record(request, installed=True)
        _phase(request, "installed", returncode=0)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as err:
        _rollback_update(
            request,
            log,
            prefix,
            runtime_backup,
            marketplace_backup,
            snapshots,
            err,
        )
        raise
    _notice(
        log,
        f"installed {request['version']}; runtime and Copilot plugin verified",
        visible=_visible(request),
    )
    _cleanup_paths((runtime_backup, marketplace_backup), log, visible=_visible(request))


def _rollback_update(
    request: dict,
    log,
    prefix: Path,
    runtime_backup: Path,
    marketplace_backup: Path,
    snapshots: list[dict],
    error: Exception,
) -> None:
    try:
        run = Path(request["status"]).parent
        _restore_marketplace(request, marketplace_backup, run)
        _restore_runtime(prefix, runtime_backup, snapshots)
        _verify_runtime(prefix, request["currentVersion"], log)
        _verify_aliases({**request, "version": request["currentVersion"]})
        _finish_record(request, installed=False)
        _phase(request, "rolled-back", error=retained_output(str(error)))
        _notice(
            log,
            f"update failed; previous version restored. {error}",
            visible=_visible(request),
        )
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as recovery_error:
        _phase(
            request,
            "damaged",
            error=retained_output(str(error)),
            recoveryError=retained_output(str(recovery_error)),
            recoveryEnvironment=str(runtime_backup),
            recoveryMarketplace=str(marketplace_backup),
        )
        raise RuntimeError(
            "installation is not verified usable after rollback failure"
        ) from recovery_error


def _cleanup_paths(paths, log, *, visible: bool) -> None:
    for path in paths:
        try:
            _remove_path(Path(path))
        except OSError as err:
            _notice(
                log,
                f"operation succeeded, but updater-state cleanup failed at {path}: {err}",
                visible=visible,
            )


def _remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        shutil.rmtree(path)


def _copilot_command(plugin: dict) -> list[str]:
    try:
        command = json.loads(plugin["copilotCommand"])
    except (KeyError, TypeError, ValueError) as err:
        raise RuntimeError("managed Copilot command metadata is invalid") from err
    if (
        not isinstance(command, list)
        or not command
        or not all(isinstance(item, str) and item for item in command)
    ):
        raise RuntimeError("managed Copilot command metadata is invalid")
    return command


def _copilot_json(command: list[str], log) -> list[dict]:
    result = subprocess.run(
        command,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=60,
        env=noninteractive_environment(),
    )
    log.write(
        json.dumps(
            {
                "command": command_text(command),
                "returncode": result.returncode,
                "output": retained_output((result.stdout or "") + (result.stderr or "")),
            },
            ensure_ascii=False,
        )
        + "\n"
    )
    log.flush()
    if result.returncode:
        raise RuntimeError(f"Copilot CLI failed ({result.returncode}): {command_text(command)}")
    try:
        payload = json.loads(result.stdout)
    except ValueError as err:
        raise RuntimeError(f"Copilot CLI returned invalid JSON: {command_text(command)}") from err
    if not isinstance(payload, list) or not all(isinstance(item, dict) for item in payload):
        raise RuntimeError(f"Copilot CLI returned an invalid list: {command_text(command)}")
    return payload


def _copilot_run(command: list[str], log) -> None:
    if _run_command(command, log, visible=True):
        raise RuntimeError(f"Copilot CLI failed: {command_text(command)}")


def _named_row(rows: list[dict], name: str) -> dict | None:
    matches = [row for row in rows if row.get("name") == name]
    if len(matches) > 1:
        raise RuntimeError(f"Copilot CLI returned duplicate {name} registrations")
    return matches[0] if matches else None


def _registered_path(value: object) -> Path | None:
    if not isinstance(value, str) or not value.strip():
        return None
    rendered = value.strip()
    if rendered.lower().startswith("local:"):
        rendered = rendered.split(":", 1)[1].strip()
    return Path(rendered).expanduser().resolve()


def _verify_plugin_registration(plugin: dict, log) -> None:
    command = _copilot_command(plugin)
    root = Path(plugin["path"]).resolve()
    marketplaces = _copilot_json([*command, "plugin", "marketplace", "list", "--json"], log)
    marketplace = _named_row(marketplaces, _MARKETPLACE_NAME)
    plugins = _copilot_json([*command, "plugin", "list", "--json"], log)
    installed = _named_row(plugins, _PLUGIN_NAME)
    if marketplace is None or _registered_path(marketplace.get("source")) != root:
        raise RuntimeError("Roundtable Copilot marketplace registration is missing")
    if (
        installed is None
        or installed.get("marketplace") != _MARKETPLACE_NAME
        or installed.get("version") != _PLUGIN_VERSION
        or installed.get("enabled") is not True
        or installed.get("source") != "live"
        or _registered_path(installed.get("installedFrom")) != root
    ):
        raise RuntimeError("Roundtable Copilot plugin registration is invalid")


def _unregister_plugin(plugin: dict, log) -> None:
    _verify_plugin_registration(plugin, log)
    command = _copilot_command(plugin)
    _copilot_run([*command, "plugin", "uninstall", _PLUGIN_NAME], log)
    _copilot_run([*command, "plugin", "marketplace", "remove", _MARKETPLACE_NAME], log)
    plugins = _copilot_json([*command, "plugin", "list", "--json"], log)
    marketplaces = _copilot_json([*command, "plugin", "marketplace", "list", "--json"], log)
    if _named_row(plugins, _PLUGIN_NAME) or _named_row(marketplaces, _MARKETPLACE_NAME):
        raise RuntimeError("Roundtable Copilot plugin or marketplace remains registered")


def _register_plugin(plugin: dict, log) -> None:
    command = _copilot_command(plugin)
    root = Path(plugin["path"]).resolve()
    marketplaces = _copilot_json([*command, "plugin", "marketplace", "list", "--json"], log)
    marketplace = _named_row(marketplaces, _MARKETPLACE_NAME)
    if marketplace is None:
        _copilot_run([*command, "plugin", "marketplace", "add", str(root)], log)
    elif _registered_path(marketplace.get("source")) != root:
        raise RuntimeError("Roundtable marketplace name belongs to another source")
    plugins = _copilot_json([*command, "plugin", "list", "--json"], log)
    installed = _named_row(plugins, _PLUGIN_NAME)
    if installed is None:
        _copilot_run(
            [*command, "plugin", "install", f"{_PLUGIN_NAME}@{_MARKETPLACE_NAME}"],
            log,
        )
    elif installed.get("marketplace") != _MARKETPLACE_NAME:
        raise RuntimeError("Roundtable plugin name belongs to another marketplace")
    elif installed.get("enabled") is not True:
        _copilot_run([*command, "plugin", "enable", _PLUGIN_NAME], log)
    _verify_plugin_registration(plugin, log)


def _stage_legacy_artifacts(
    run: Path,
    prefix: Path,
) -> tuple[list[tuple[Path, Path]], list[Path], list[Path]]:
    skills = legacy_skill_paths()
    runtimes = legacy_runtime_paths(prefix)
    moved: list[tuple[Path, Path]] = []
    try:
        for index, source in enumerate([*skills, *runtimes]):
            backup = run / "legacy-artifacts" / f"{index:04d}"
            backup.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            _replace_path(source, backup)
            moved.append((source, backup))
        return moved, skills, runtimes
    except BaseException:
        _restore_legacy_artifacts(moved)
        raise


def _restore_legacy_artifacts(moved: list[tuple[Path, Path]]) -> None:
    for destination, backup in reversed(moved):
        if not backup.exists() and not backup.is_symlink():
            continue
        if destination.exists() or destination.is_symlink():
            raise RuntimeError(
                f"legacy artifact destination was recreated; backup preserved at {backup}"
            )
        destination.parent.mkdir(parents=True, exist_ok=True)
        _replace_path(backup, destination)


def _remove_legacy_registry() -> None:
    registry = legacy_skill_registry()
    registry.unlink(missing_ok=True)
    registry.with_suffix(".lock").unlink(missing_ok=True)


def _restore_legacy_registry(snapshot: bytes | None) -> None:
    registry = legacy_skill_registry()
    if snapshot is None:
        registry.unlink(missing_ok=True)
        return
    registry.parent.mkdir(parents=True, exist_ok=True)
    registry.write_bytes(snapshot)


def _validate_uninstall_aliases(request: dict, log) -> None:
    _verify_aliases({**request, "version": request["currentVersion"]})
    receipt = tomllib.loads(
        (Path(request["installation"]["prefix"]) / "uv-receipt.toml").read_text(encoding="utf-8")
    )
    entries = receipt.get("tool", {}).get("entrypoints", [])
    expected = {str(item["path"]) for item in _snapshot_aliases(request)}
    recorded = {str(Path(item["install-path"])) for item in entries if "install-path" in item}
    if not expected <= recorded:
        raise RuntimeError("uv receipt does not own both command aliases; no files removed")
    _verify_runtime(Path(request["installation"]["prefix"]), request["currentVersion"], log)


def _uninstall_environment(request: dict) -> dict[str, str]:
    return {
        **noninteractive_environment(),
        "UV_TOOL_DIR": str(Path(request["installation"]["prefix"]).parent),
        "UV_TOOL_BIN_DIR": request["installation"]["toolBin"],
    }


def _verify_removed(request: dict, prefix: Path) -> None:
    binaries = Path(request["installation"]["toolBin"])
    paths = [
        prefix,
        *(
            binaries / (name + (".exe" if sys.platform == "win32" else ""))
            for name in ("roundtable", "rt")
        ),
    ]
    if any(path.exists() or path.is_symlink() for path in paths):
        raise RuntimeError(f"uv uninstall left runtime/aliases present: {paths}")


def _uninstall(request: dict, log, prefix: Path) -> None:
    run = Path(request["status"]).parent
    plugin = request.get("plugin")
    _validate_uninstall_aliases(request, log)
    snapshots = _snapshot_aliases(request)
    runtime_backup = _backup_runtime(prefix, run)
    registry = legacy_skill_registry()
    registry_snapshot = registry.read_bytes() if registry.is_file() else None
    moved_legacy, legacy_skills, legacy_runtimes = _stage_legacy_artifacts(run, prefix)
    marketplace_backup = run / "marketplace-backup"
    try:
        _phase(request, "unregistering-plugin")
        if isinstance(plugin, dict):
            _unregister_plugin(plugin, log)
            marketplace_backup = _remove_marketplace(request, run)
        _phase(request, "uninstalling")
        command = [
            request["installation"]["managerPython"],
            "-m",
            "uv",
            "tool",
            "uninstall",
            "roundtable",
        ]
        if _run_command(command, log, env=_uninstall_environment(request)):
            raise RuntimeError("uv uninstall failed")
        _verify_removed(request, prefix)
        _remove_legacy_registry()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as err:
        _rollback_uninstall(
            request,
            log,
            prefix,
            runtime_backup,
            marketplace_backup,
            moved_legacy,
            snapshots,
            registry_snapshot,
            err,
        )
        raise
    _finish_uninstall(
        request,
        runtime_backup,
        marketplace_backup,
        moved_legacy,
        legacy_skills,
        legacy_runtimes,
        log,
    )


def _rollback_uninstall(
    request: dict,
    log,
    prefix: Path,
    runtime_backup: Path,
    marketplace_backup: Path,
    moved_legacy: list[tuple[Path, Path]],
    snapshots: list[dict],
    registry_snapshot: bytes | None,
    error: Exception,
) -> None:
    try:
        _restore_runtime(prefix, runtime_backup, snapshots)
        plugin = request.get("plugin")
        if isinstance(plugin, dict):
            _restore_marketplace(request, marketplace_backup, Path(request["status"]).parent)
            _register_plugin(plugin, log)
        _restore_legacy_artifacts(moved_legacy)
        _restore_legacy_registry(registry_snapshot)
        _verify_runtime(prefix, request["currentVersion"], log)
        _verify_aliases({**request, "version": request["currentVersion"]})
        write_json(
            installation_directory(prefix) / "installation.json",
            request["installation"],
        )
        _phase(request, "rolled-back", error=retained_output(str(error)))
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as recovery_error:
        _phase(
            request,
            "damaged",
            error=retained_output(str(error)),
            recoveryError=retained_output(str(recovery_error)),
            recoveryEnvironment=str(runtime_backup),
            recoveryMarketplace=str(marketplace_backup),
            legacyBackups=[str(backup) for _, backup in moved_legacy],
        )
        raise RuntimeError("uninstall recovery incomplete; preserve recorded backups") from (
            recovery_error
        )


def _finish_uninstall(
    request: dict,
    runtime_backup: Path,
    marketplace_backup: Path,
    moved_legacy: list[tuple[Path, Path]],
    legacy_skills: list[Path],
    legacy_runtimes: list[Path],
    log,
) -> None:
    directory = installation_directory(Path(request["installation"]["prefix"]))
    failures = []
    for path in (
        runtime_backup,
        marketplace_backup,
        *(backup for _, backup in moved_legacy),
        directory / "runs",
    ):
        try:
            _remove_path(Path(path))
        except OSError as err:
            failures.append(retained_output(str(err)))
    for path in (
        directory / "installation.json",
        Path(request["status"]).parent / "request.json",
        Path(request["status"]).parent / "update_helper.py",
        Path(request["status"]).parent / "_update_support.py",
    ):
        try:
            path.unlink(missing_ok=True)
        except OSError as err:
            failures.append(retained_output(str(err)))
    if failures:
        _phase(request, "uninstalled-with-leftovers", returncode=1, cleanupErrors=failures)
        raise RuntimeError(f"uninstall cleanup incomplete; inspect {request['status']}")
    _phase(
        request,
        "uninstalled",
        returncode=0,
        removedLegacySkills=[str(path) for path in legacy_skills],
        removedLegacyRuntimes=[str(path) for path in legacy_runtimes],
    )
    _notice(log, "uninstalled Roundtable runtime, plugin, and legacy artifacts")


def _managed_main(path: Path) -> int:
    request = read_json(path)
    if request is None:
        raise RuntimeError(f"prepared update request is missing: {path}")
    with Path(request["log"]).open("a", encoding="utf-8") as log:
        try:
            _phase(request, "waiting-for-exit")
            for pid in request["parentPids"]:
                wait_for_pid_exit(int(pid), timeout=86400)
            prefix = _validate_installation(request)
            directory = installation_directory(prefix)
            with FileLock(directory / "lock"):
                _wait_for_invocations(directory)
                prefix = _validate_installation(request)
                current = read_json(directory / "installation.json") or {}
                pending = current.get("pending")
                if pending and pending.get("request") != str(path):
                    raise RuntimeError("operation was superseded; no files changed")
                if request.get("operation") == "uninstall":
                    _uninstall(request, log, prefix)
                else:
                    _replace(request, log, prefix)
            return 0
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as err:
            status = read_json(Path(request["status"])) or {}
            if status.get("state") not in {
                "rolled-back",
                "damaged",
                "installed",
                "uninstalled",
                "uninstalled-with-leftovers",
            }:
                _phase(request, "failed", error=retained_output(str(err)))
            _notice(
                log,
                f"{err}. Diagnostics: {request['status']}; log: {request['log']}",
                visible=_visible(request),
            )
            return 1


def _reserve_request(record_path: Path, path: Path) -> None:
    record = read_json(record_path)
    request = read_json(path)
    if record is None or request is None:
        raise RuntimeError("uninstall preparation lost its installation/request record")
    record["pending"] = {
        "operation": request.get("operation", "update"),
        "status": request["status"],
        "log": request["log"],
        "request": str(path),
        "helperPid": os.getpid(),
        "automatic": False,
    }
    write_json(record_path, record)


def _run_capture(command: list[str]) -> str:
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        timeout=60,
        env=noninteractive_environment(),
    )
    if result.returncode:
        output = retained_output((result.stdout or "") + (result.stderr or ""))
        raise RuntimeError(f"{command_text(command)} exited {result.returncode}: {output}")
    return result.stdout


def _tool_uninstall_main(args: argparse.Namespace) -> int:
    if not args.manager_python or not args.tool_bin:
        raise ValueError("external manager Python and uv tool bin are required")
    prefix = Path(args.uninstall_tool).resolve()
    record_path = installation_directory(prefix) / "installation.json"
    plan = _tool_uninstall_plan(args, record_path)
    if args.dry_run:
        print(json.dumps(plan, sort_keys=True))
        return 0
    with FileLock(record_path.parent / "lock"):
        record = plan["installation"]
        write_json(record_path, record)
        path = _prepare_tool_uninstall(record_path, plan)
        _reserve_request(record_path, path)
    return _managed_main(path)


def _tool_uninstall_plan(args: argparse.Namespace, record_path: Path) -> dict:
    prefix = Path(args.uninstall_tool).resolve()
    record = read_json(record_path)
    legacy = record is None or not isinstance(record.get("copilotPlugin"), dict)
    if record is None:
        actual = _run_capture(
            [
                _runtime_python(prefix),
                "-I",
                "-c",
                "from importlib.metadata import version; print(version('roundtable'))",
            ]
        ).strip()
        record = {
            "schemaVersion": 1,
            "prefix": str(prefix),
            "managerPython": str(Path(args.manager_python).resolve()),
            "toolBin": str(Path(args.tool_bin).resolve()),
            "version": actual,
            "dependencyIndex": None,
            "pin": None,
            "pinSource": None,
            "copilotPlugin": None,
            "pending": None,
        }
    elif record.get("schemaVersion") != 1 or record.get("prefix") != str(prefix):
        raise RuntimeError(f"incompatible managed installation: {record_path}")
    plan = {
        "installation": record,
        "plugin": record.get("copilotPlugin"),
        "legacySkills": [str(path) for path in legacy_skill_paths()],
        "legacyRuntimes": [str(path) for path in legacy_runtime_paths(prefix)],
        "legacyInstallation": legacy,
    }
    request = {
        **plan,
        "operation": "uninstall",
        "currentVersion": record["version"],
        "version": record["version"],
    }
    _validate_installation(request)
    _validate_uninstall_aliases(request, io.StringIO())
    return plan


def _prepare_tool_uninstall(record_path: Path, plan: dict) -> Path:
    record = plan["installation"]
    run = state_directory() / "uninstalls" / uuid.uuid4().hex
    run.mkdir(parents=True, mode=0o700)
    request = {
        "schemaVersion": 1,
        "operation": "uninstall",
        **plan,
        "currentVersion": record["version"],
        "version": record["version"],
        "source": "",
        "status": str(run / "status.json"),
        "log": str(run / "uninstall.log"),
        "parentPids": [],
    }
    path = run / "request.json"
    write_json(path, request)
    return path


if __name__ == "__main__":
    raise SystemExit(main())
