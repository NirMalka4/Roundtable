"""Install Roundtable from a configured feed or checkout, or prepare a contributor environment."""

from __future__ import annotations

import argparse
import contextlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import uuid
import zipfile
from dataclasses import dataclass
from email.parser import Parser
from pathlib import Path
from urllib.parse import unquote, urlsplit, urlunsplit

_REPOSITORY_ROOT = Path(__file__).resolve().parent.parent
if str(_REPOSITORY_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPOSITORY_ROOT))

_MARKER = ".roundtable-bootstrap"
_MINIMUM = (3, 12)
_ADO_UPDATE_REQUIREMENTS = ("pip", "keyring", "artifacts-keyring")
_UV_INDEX_OVERRIDES = ("UV_DEFAULT_INDEX", "UV_INDEX", "UV_INDEX_URL")
_UPDATE_FILENAME = "update.yaml"
_PROCESS_TIMEOUT = 180
_ERROR_LIMIT = 4000
_WHEEL_NAME = re.compile(
    r"roundtable-(?P<version>\d+\.\d+\.\d+)(?:-\d[^-]*)?-[^-]+-[^-]+-[^-]+\.whl",
    re.IGNORECASE,
)


class _InvalidUpdateSource(RuntimeError):
    """Invalid configuration must be rejected before contacting any index."""


@dataclass(frozen=True)
class Bootstrap:
    root: Path
    environment: Path
    python: Path
    pip: tuple[str, ...]


def repository_root() -> Path:
    root = Path(__file__).resolve().parent.parent
    if not (root / "pyproject.toml").is_file():
        raise RuntimeError(f"repository root has no pyproject.toml: {root}")
    return root


def resolve_bootstrap(root: Path) -> Bootstrap:
    resolved_root = root.resolve()
    environment = resolved_root / ".venv"
    python = (
        environment / "Scripts" / "python.exe"
        if sys.platform == "win32"
        else environment / "bin" / "python"
    )
    return Bootstrap(
        root=resolved_root,
        environment=environment,
        python=python,
        pip=(str(python), "-m", "pip"),
    )


def validate_python(root: Path) -> None:
    metadata = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    requirement = metadata["project"]["requires-python"]
    if requirement != ">=3.12":
        raise RuntimeError(f"unsupported project Python requirement: {requirement!r}")
    if sys.version_info < _MINIMUM:
        found = ".".join(str(part) for part in sys.version_info[:3])
        raise RuntimeError(f"Roundtable requires Python 3.12+; found {found}")


def _user_update_path(
    *,
    env: dict[str, str] | None = None,
    home: Path | None = None,
    platform: str | None = None,
) -> Path:
    values = os.environ if env is None else env
    user_home = Path.home() if home is None else home
    current_platform = sys.platform if platform is None else platform
    if current_platform == "win32":
        base = Path(values.get("APPDATA") or user_home / "AppData" / "Roaming")
        return base / "Roundtable" / _UPDATE_FILENAME
    if current_platform == "darwin":
        return user_home / "Library" / "Application Support" / "Roundtable" / _UPDATE_FILENAME
    base = Path(values.get("XDG_CONFIG_HOME") or user_home / ".config")
    return base / "roundtable" / _UPDATE_FILENAME


def _validate_update_source(source: str, *, source_name: str) -> str:
    value = source.strip()
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise _InvalidUpdateSource(f"{source_name} is not a valid index URL") from None
    if not value:
        raise _InvalidUpdateSource(f"{source_name} must not be blank")
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or any(character.isspace() for character in value)
        or "\\" in value
        or port == 0
    ):
        raise _InvalidUpdateSource(f"{source_name} must be an HTTP(S) PyPI simple-index URL")
    if parsed.username is not None or parsed.password is not None:
        raise _InvalidUpdateSource(f"{source_name} must not contain credentials")
    if parsed.query or parsed.fragment or not parsed.path.rstrip("/").endswith("/simple"):
        raise _InvalidUpdateSource(
            f"{source_name} must end in /simple or /simple/ with no query or fragment"
        )
    return value


def _read_owned_update_source(path: Path) -> str | None:
    if not path.is_file():
        return None
    match = re.fullmatch(
        r"\s*# Roundtable updater settings; this file contains no credentials\.\s*"
        r"source:\s*(?P<source>\"(?:[^\"\\]|\\.)*\")\s*",
        path.read_text(encoding="utf-8"),
    )
    if match is None:
        raise _InvalidUpdateSource(f"Roundtable user update settings are malformed: {path}")
    try:
        source = json.loads(match.group("source"))
    except json.JSONDecodeError:
        raise _InvalidUpdateSource(
            f"Roundtable user update settings are malformed: {path}"
        ) from None
    return _validate_update_source(source, source_name=str(path))


def _workspace_update_source(root: Path) -> str | None:
    path = root / "roundtable.yaml"
    if not path.is_file():
        return None
    in_update = False
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        indent = len(line) - len(line.lstrip())
        if indent == 0:
            content = line.strip()
            flow = re.fullmatch(r"update:\s*\{(?P<body>.*)\}\s*(?:#.*)?", content)
            if flow:
                match = re.search(
                    r"""(?:^|,)\s*source\s*:\s*
                    (?P<source>"(?:[^"\\]|\\.)*"|'(?:[^']|'')*'|[^,]+?)
                    \s*(?:,|$)""",
                    flow.group("body"),
                    re.VERBOSE,
                )
                if match:
                    raw = match.group("source").strip()
                    if raw.startswith('"'):
                        raw = json.loads(raw)
                    elif raw.startswith("'"):
                        raw = raw[1:-1].replace("''", "'")
                    return _validate_update_source(raw, source_name=str(path))
                return None
            in_update = re.fullmatch(r"update:\s*(?:#.*)?", content) is not None
            continue
        if in_update and indent > 0:
            match = re.match(r"\s*source:\s*(?P<source>[^#]+)", line)
            if match:
                raw = match.group("source").strip().strip("'\"")
                return _validate_update_source(raw, source_name=str(path))
    return None


def _write_user_update_source(path: Path, source: str, *, dry_run: bool) -> None:
    rendered = (
        "# Roundtable updater settings; this file contains no credentials.\n"
        f"source: {json.dumps(source)}\n"
    )
    _stage("Configuring future updates")
    if dry_run:
        print(f"Would atomically write {path}:\n{rendered}", end="")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(rendered, encoding="utf-8")
    os.replace(temporary, path)
    print(f"Saved update source in {path}")


def _resolve_update_source(
    root: Path,
    supplied: str | None,
    *,
    dry_run: bool,
) -> str | None:
    if supplied is not None:
        source = _validate_update_source(supplied, source_name="--update-source")
        _write_user_update_source(_user_update_path(), source, dry_run=dry_run)
        return source
    if "ROUNDTABLE_UPDATE_SOURCE" in os.environ:
        return _validate_update_source(
            os.environ["ROUNDTABLE_UPDATE_SOURCE"], source_name="ROUNDTABLE_UPDATE_SOURCE"
        )
    return _workspace_update_source(root) or _read_owned_update_source(_user_update_path())


def _credential_free_url(value: str) -> str:
    try:
        parsed = urlsplit(value)
        return urlunsplit((parsed.scheme, parsed.netloc.rsplit("@", 1)[-1], parsed.path, "", ""))
    except ValueError:
        return "[redacted URL]"


def _safe_text(
    value: object, *, limit: int = _ERROR_LIMIT, env: dict[str, str] | None = None
) -> str:
    """Keep standalone bootstrap diagnostics free of URL and environment secrets."""
    text = str(value)
    secrets: set[str] = set()
    values = dict(os.environ)
    if env is not None:
        values.update(env)
    for name, raw in values.items():
        if raw and re.search(r"(?:TOKEN|PASSWORD|SECRET|API_KEY|PAT)(?:$|_)", name, re.IGNORECASE):
            secrets.add(raw)
        for match in re.finditer(r"(?i)https?://[^\s'\"<>]+", raw):
            try:
                parsed = urlsplit(match.group())
                for secret in (parsed.username, parsed.password, parsed.query, parsed.fragment):
                    if secret:
                        secrets.update((secret, unquote(secret)))
            except ValueError:
                secrets.add(match.group())
    text = re.sub(
        r"(?i)https?://[^\s'\"<>]+", lambda match: _credential_free_url(match.group()), text
    )
    text = re.sub(r"(?im)\bauthorization\s*[:=][^\r\n]+", "Authorization: [redacted]", text)
    text = re.sub(
        r"(?i)\b(password|token|pat|api[_-]?key|secret)\s*[:=]\s*[^\s,;]+",
        r"\1=[redacted]",
        text,
    )
    for secret in sorted(secrets, key=len, reverse=True):
        text = text.replace(secret, "[redacted]")
    if len(text) > limit:
        text = text[:limit] + "\n[truncated]"
    return text


def _failure_evidence(err: Exception, *, env: dict[str, str] | None = None) -> str:
    # Budget each excerpt separately so a noisy primary failure cannot hide recovery failure.
    if isinstance(err, subprocess.CalledProcessError):
        summary = f"Command returned non-zero exit status {err.returncode}: {err.cmd}"
    elif isinstance(err, subprocess.TimeoutExpired):
        summary = f"Command timed out after {err.timeout} seconds: {err.cmd}"
    else:
        return _safe_text(err, limit=1800, env=env)
    parts = [_safe_text(summary, limit=500, env=env)]
    if isinstance(err, (subprocess.CalledProcessError, subprocess.TimeoutExpired)):
        for name in ("stdout", "stderr"):
            if output := getattr(err, name, None):
                parts.append(f"{name}: {_safe_text(output, limit=500, env=env)}")
    return "\n".join(parts)


def _print(command: list[str]) -> None:
    print(_safe_text(subprocess.list2cmdline(command)))


def _stage(message: str) -> None:
    print(f"==> {message}")


def _run(
    command: list[str],
    root: Path,
    *,
    env: dict[str, str] | None = None,
    timeout: float = _PROCESS_TIMEOUT,
) -> None:
    try:
        result = subprocess.run(
            command,
            cwd=root,
            check=True,
            env=env,
            capture_output=True,
            text=True,
            input="",
            timeout=timeout,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as err:
        raise RuntimeError(_failure_evidence(err, env=env)) from None
    if output := getattr(result, "stdout", ""):
        print(_safe_text(output, env=env), end="")
    if output := getattr(result, "stderr", ""):
        print(_safe_text(output, env=env), end="", file=sys.stderr)


def _run_or_print(
    command: list[str],
    root: Path,
    dry_run: bool,
    *,
    env: dict[str, str] | None = None,
) -> None:
    if dry_run:
        _print(command)
    else:
        _run(command, root, env=env)


def _uv_command(*args: str) -> list[str]:
    return [sys.executable, "-m", "uv", *args]


def _configured_pip_index(root: Path, env: dict[str, str]) -> str | None:
    if index := env.get("PIP_INDEX_URL"):
        return index
    result = subprocess.run(
        [sys.executable, "-m", "pip", "config", "get", "global.index-url"],
        cwd=root,
        check=False,
        capture_output=True,
        text=True,
        env=env,
        timeout=_PROCESS_TIMEOUT,
    )
    if result.returncode != 0:
        return None
    return getattr(result, "stdout", "").strip() or None


def _uv_environment(root: Path) -> dict[str, str]:
    env = dict(os.environ)
    if any(env.get(name) for name in _UV_INDEX_OVERRIDES):
        return env
    if index := _configured_pip_index(root, env):
        env["UV_DEFAULT_INDEX"] = index
    return env


def _uv_available(root: Path, env: dict[str, str]) -> bool:
    result = subprocess.run(
        _uv_command("--version"),
        cwd=root,
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        timeout=_PROCESS_TIMEOUT,
    )
    return result.returncode == 0


def _ensure_uv(root: Path, dry_run: bool, env: dict[str, str]) -> None:
    _stage("Checking uv")
    if dry_run:
        print("If uv is unavailable, install it using the dependency configuration:")
        _print([sys.executable, "-m", "pip", "install", "--user", "--upgrade", "uv"])
        return
    if _uv_available(root, env):
        return
    _stage("Installing uv")
    install_uv = [sys.executable, "-m", "pip", "install", "--user", "--upgrade", "uv"]
    _run_or_print(install_uv, root, dry_run, env=env)
    if not dry_run:
        _run(_uv_command("--version"), root, env=env)


def _tool_executable(tool_bin: Path, name: str) -> Path:
    suffix = ".exe" if sys.platform == "win32" else ""
    executable = tool_bin / f"{name}{suffix}"
    if not executable.is_file():
        raise RuntimeError(f"uv tool installation did not create {executable}")
    return executable


def _locate_tool_bin(root: Path, env: dict[str, str]) -> Path:
    result = subprocess.run(
        _uv_command("tool", "dir", "--bin"),
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
        env=env,
        timeout=_PROCESS_TIMEOUT,
    )
    rendered = result.stdout.strip()
    if not rendered:
        raise RuntimeError("uv returned an empty tool executable directory")
    tool_bin = Path(rendered).expanduser()
    if not tool_bin.is_absolute():
        raise RuntimeError(f"uv returned a non-absolute tool executable directory: {rendered}")
    return tool_bin


def _verify_tools(root: Path, env: dict[str, str]) -> Path:
    tool_bin = _locate_tool_bin(root, env)
    for name in ("roundtable", "rt"):
        executable = _tool_executable(tool_bin, name)
        _run([str(executable), "--version"], root, env=env)
    print(f"Installed Roundtable executables in {tool_bin}")
    return tool_bin


def _environment_python(environment: Path) -> Path:
    return environment / ("Scripts/python.exe" if sys.platform == "win32" else "bin/python")


def _register_managed_installation(
    root: Path,
    tool_bin: Path,
    plugin: dict[str, str],
    env: dict[str, str],
) -> None:
    _stage("Registering managed installation and recovery state")
    result = subprocess.run(
        _uv_command("tool", "dir"),
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
        env=env,
        timeout=_PROCESS_TIMEOUT,
    )
    tool_dir = Path(result.stdout.strip()).expanduser()
    if not result.stdout.strip() or not tool_dir.is_absolute():
        raise RuntimeError("uv returned an empty or non-absolute tool environment directory")
    python = _environment_python(tool_dir / "roundtable")
    if not python.is_file():
        raise RuntimeError(f"uv tool installation did not create its interpreter: {python}")
    dependency_index = env.get("UV_DEFAULT_INDEX") or env.get("UV_INDEX_URL") or env.get("UV_INDEX")
    # Named/multiple UV_INDEX entries remain uv configuration, not a single persisted URL.
    if dependency_index and (
        not dependency_index.lower().startswith(("http://", "https://"))
        or any(character.isspace() for character in dependency_index)
    ):
        dependency_index = None
    _run(_registration_command(python, tool_bin, dependency_index, plugin), root, env=env)


def _registration_command(
    python: Path,
    tool_bin: Path,
    dependency_index: str | None,
    plugin: dict[str, str],
) -> list[str]:
    # -I excludes this checkout; only the verified installed runtime may register ownership.
    return [
        str(python),
        "-I",
        "-c",
        "from roundtable.updater import register_managed_installation; "
        "import json, sys; register_managed_installation("
        "manager_python=sys.argv[1], tool_bin=sys.argv[2], "
        "dependency_index=sys.argv[3] or None, copilot_plugin=json.loads(sys.argv[4]), "
        "lock_held=True)",
        sys.executable,
        str(tool_bin),
        _safe_text(_credential_free_url(dependency_index)) if dependency_index else "",
        json.dumps(plugin, ensure_ascii=False, sort_keys=True),
    ]


def _preflight_copilot(*, dry_run: bool) -> list[str]:
    _stage("Checking GitHub Copilot CLI plugin support")
    if dry_run:
        print("Resolve `copilot`, then verify plugin and marketplace JSON commands.")
        return ["copilot"]
    from roundtable.copilot_plugin import verify_copilot

    return verify_copilot()


def _plugin_install_command(
    python: Path,
    copilot: list[str],
) -> list[str]:
    return [
        str(python),
        "-I",
        "-c",
        "import json, sys; "
        "from roundtable import __version__; "
        "from roundtable.copilot_plugin import install_plugin; "
        "print(json.dumps(install_plugin("
        "version=__version__, command=json.loads(sys.argv[1])), sort_keys=True))",
        json.dumps(copilot),
    ]


def _install_copilot_plugin(
    root: Path,
    python: Path,
    copilot: list[str],
    env: dict[str, str],
) -> dict[str, str]:
    _stage("Installing Roundtable Copilot plugin")
    command = _plugin_install_command(python, copilot)
    try:
        result = subprocess.run(
            command,
            cwd=root,
            check=True,
            env=env,
            capture_output=True,
            text=True,
            input="",
            timeout=_PROCESS_TIMEOUT,
        )
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as err:
        raise RuntimeError(_failure_evidence(err, env=env)) from None
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as err:
        raise RuntimeError("installed runtime returned invalid Copilot plugin metadata") from err
    if not isinstance(payload, dict) or not all(
        isinstance(name, str) and isinstance(value, str) and value
        for name, value in payload.items()
    ):
        raise RuntimeError("installed runtime returned invalid Copilot plugin ownership")
    return payload


def _tool_install_command(target: Path) -> list[str]:
    command = _uv_command("tool", "install", "--force", "--python", sys.executable)
    for requirement in _ADO_UPDATE_REQUIREMENTS:
        command.extend(("--with", requirement))
    return [*command, str(target)]


def _install_candidate(
    bootstrap: Bootstrap,
    target: Path,
    env: dict[str, str],
    copilot: list[str],
) -> None:
    support = _lifecycle_support()
    tool_dir = _locate_tool_directory(bootstrap.root, env)
    prefix = tool_dir / "roundtable"
    directory = support.installation_directory(prefix)
    with support.FileLock(directory / "lock"):
        record = support.read_json(directory / "installation.json") or {}
        pending = record.get("pending")
        if pending:
            status = support.read_json(Path(pending["status"])) or {}
            if support.process_running(int(pending["helperPid"])) or status.get("state") not in {
                "installed",
                "failed",
                "rolled-back",
            }:
                raise RuntimeError(f"finish or repair the pending operation: {pending['status']}")
        for lease in (directory / "active").glob("*.json"):
            active = support.read_json(lease)
            if active and support.process_running(int(active["pid"])):
                raise RuntimeError(
                    f"Roundtable is running (pid {active['pid']}); close it before reinstall"
                )
        snapshot = _snapshot_installation(prefix, directory, record, env)
        preserve_snapshot = False
        try:
            _run(_tool_install_command(target), bootstrap.root, env=env)
            _stage("Verifying roundtable and rt")
            tool_bin = _verify_tools(bootstrap.root, env)
            tool_python = _environment_python(prefix)
            plugin = _install_copilot_plugin(
                bootstrap.root,
                tool_python,
                copilot,
                env,
            )
            _register_managed_installation(bootstrap.root, tool_bin, plugin, env)
            _remove_legacy_artifacts(prefix)
        except BaseException as error:
            try:
                _restore_installation(snapshot, prefix, directory, copilot, env)
            except BaseException as recovery_error:
                preserve_snapshot = True
                raise RuntimeError(
                    "Roundtable installation failed and rollback was incomplete: "
                    f"{_failure_evidence(recovery_error, env=env)}. "
                    f"Preserve {snapshot['operation']}"
                ) from error
            raise
        finally:
            if not preserve_snapshot:
                _cleanup_snapshot(snapshot)


def _snapshot_installation(
    prefix: Path,
    directory: Path,
    record: dict,
    env: dict[str, str],
) -> dict:
    from roundtable import copilot_plugin

    support = _lifecycle_support()
    operation = directory / "bootstrap" / uuid.uuid4().hex
    operation.mkdir(parents=True, exist_ok=False)
    runtime = operation / "runtime"
    if prefix.is_dir():
        shutil.copytree(prefix, runtime, symlinks=True)
    tool_bin = _locate_tool_bin(prefix.parent.parent, env)
    aliases = _snapshot_aliases(tool_bin)
    plugin_root = support.state_directory() / "copilot-marketplace"
    plugin = operation / "plugin"
    if plugin_root.is_dir():
        if not isinstance(record.get("copilotPlugin"), dict):
            raise RuntimeError("Roundtable plugin files exist without managed ownership")
        copilot_plugin.validate_marketplace(
            plugin_root,
            content_hash=record["copilotPlugin"].get("contentHash"),
        )
        shutil.copytree(plugin_root, plugin, symlinks=True)
    legacy = _snapshot_legacy_artifacts(support, operation, prefix)
    return {
        "operation": operation,
        "runtime": runtime,
        "aliases": aliases,
        "toolBin": tool_bin,
        "plugin": plugin,
        "pluginRoot": plugin_root,
        "legacy": legacy,
        "registry": (
            support.legacy_skill_registry().read_bytes()
            if support.legacy_skill_registry().is_file()
            else None
        ),
        "record": dict(record) if record else None,
    }


def _snapshot_aliases(tool_bin: Path) -> list[dict]:
    snapshots = []
    for name in ("roundtable", "rt"):
        suffix = ".exe" if sys.platform == "win32" else ""
        path = tool_bin / f"{name}{suffix}"
        if not path.is_file() and not path.is_symlink():
            continue
        item = {"path": path, "mode": path.stat().st_mode}
        if path.is_symlink():
            item["link"] = os.readlink(path)
        else:
            item["content"] = path.read_bytes()
        snapshots.append(item)
    return snapshots


def _snapshot_legacy_artifacts(
    support,
    operation: Path,
    prefix: Path,
) -> list[tuple[Path, Path]]:
    snapshots = []
    paths = [*support.legacy_skill_paths(), *support.legacy_runtime_paths(prefix)]
    for index, source in enumerate(paths):
        backup = operation / "legacy" / f"{index:04d}"
        backup.parent.mkdir(parents=True, exist_ok=True)
        _copy_path(source, backup)
        snapshots.append((source, backup))
    return snapshots


def _remove_legacy_artifacts(prefix: Path) -> None:
    support = _lifecycle_support()
    registry = support.legacy_skill_registry()
    lock = registry.with_suffix(".lock")
    with support.FileLock(lock):
        paths = [*support.legacy_skill_paths(), *support.legacy_runtime_paths(prefix)]
        for path in paths:
            _remove_path(path)
        registry.unlink(missing_ok=True)
    lock.unlink(missing_ok=True)


def _restore_installation(
    snapshot: dict,
    prefix: Path,
    directory: Path,
    copilot: list[str],
    env: dict[str, str],
) -> None:
    from roundtable import copilot_plugin

    plugin_root = snapshot["pluginRoot"]
    with contextlib.suppress(OSError, RuntimeError, subprocess.SubprocessError):
        copilot_plugin.unregister_plugin(plugin_root, command=copilot)
    _remove_path(plugin_root)
    if snapshot["plugin"].is_dir():
        shutil.copytree(snapshot["plugin"], plugin_root, symlinks=True)
        copilot_plugin.register_plugin(
            plugin_root,
            command=copilot,
        )
    _restore_legacy_snapshot(snapshot)

    with contextlib.suppress(OSError, RuntimeError, subprocess.SubprocessError):
        _run(_uv_command("tool", "uninstall", "roundtable"), prefix.parent, env=env)
    _remove_path(prefix)
    if snapshot["runtime"].is_dir():
        shutil.copytree(snapshot["runtime"], prefix, symlinks=True)
    _restore_aliases(snapshot["aliases"], snapshot["toolBin"])
    record_path = directory / "installation.json"
    if snapshot["record"] is None:
        record_path.unlink(missing_ok=True)
    else:
        support = _lifecycle_support()
        support.write_json(record_path, snapshot["record"])


def _restore_legacy_snapshot(snapshot: dict) -> None:
    for destination, backup in snapshot["legacy"]:
        _remove_path(destination)
        destination.parent.mkdir(parents=True, exist_ok=True)
        _copy_path(backup, destination)
    support = _lifecycle_support()
    registry = support.legacy_skill_registry()
    if snapshot["registry"] is None:
        registry.unlink(missing_ok=True)
    else:
        registry.parent.mkdir(parents=True, exist_ok=True)
        registry.write_bytes(snapshot["registry"])


def _restore_aliases(snapshots: list[dict], tool_bin: Path) -> None:
    suffix = ".exe" if sys.platform == "win32" else ""
    for name in ("roundtable", "rt"):
        (tool_bin / f"{name}{suffix}").unlink(missing_ok=True)
    for item in snapshots:
        path = item["path"]
        if "link" in item:
            path.symlink_to(item["link"])
        else:
            path.write_bytes(item["content"])
            path.chmod(item["mode"])


def _remove_path(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.exists():
        shutil.rmtree(path)


def _copy_path(source: Path, destination: Path) -> None:
    if source.is_symlink():
        destination.symlink_to(os.readlink(source), target_is_directory=source.is_dir())
    elif source.is_dir():
        shutil.copytree(source, destination, symlinks=True)
    else:
        shutil.copy2(source, destination, follow_symlinks=False)


def _cleanup_snapshot(snapshot: dict) -> None:
    _remove_path(snapshot["operation"])


def _locate_tool_directory(root: Path, env: dict[str, str]) -> Path:
    result = subprocess.run(
        _uv_command("tool", "dir"),
        cwd=root,
        env=env,
        check=True,
        capture_output=True,
        text=True,
        timeout=_PROCESS_TIMEOUT,
    )
    path = Path(result.stdout.strip()).expanduser()
    if not result.stdout.strip() or not path.is_absolute():
        raise RuntimeError("uv returned an empty or non-absolute tool environment directory")
    return path


def _lifecycle_support():
    path = Path(__file__).resolve().parent.parent / "roundtable" / "_update_support.py"
    spec = importlib.util.spec_from_file_location("_roundtable_bootstrap_support", path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load lifecycle coordination: {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _feed_environment(env: dict[str, str]) -> dict[str, str]:
    # Release acquisition must not inherit extra indexes, find-links, or version constraints.
    feed_env = {
        name: value
        for name, value in env.items()
        if name
        not in {
            "PIP_INDEX_URL",
            "PIP_EXTRA_INDEX_URL",
            "PIP_FIND_LINKS",
            "PIP_NO_INDEX",
            "PIP_TRUSTED_HOST",
            "PIP_PRE",
            "PIP_CONSTRAINT",
            "PIP_REQUIREMENT",
        }
    }
    feed_env.update(
        PIP_CONFIG_FILE=os.devnull,
        PIP_NO_INPUT="1",
        PIP_KEYRING_PROVIDER="import",
        PIP_DISABLE_PIP_VERSION_CHECK="1",
        ARTIFACTS_KEYRING_NONINTERACTIVE_MODE="true",
    )
    return feed_env


def _download_command(python: Path, source: str, destination: Path) -> list[str]:
    return [
        str(python),
        "-m",
        "pip",
        "download",
        "--no-deps",
        "--only-binary=:all:",
        "--index-url",
        source,
        "--dest",
        str(destination),
        "roundtable",
    ]


def _verify_wheel(directory: Path) -> Path:
    wheels = list(directory.glob("*.whl"))
    if len(wheels) != 1:
        raise RuntimeError(
            f"feed acquisition expected exactly one Roundtable wheel; got {len(wheels)}"
        )
    wheel = wheels[0]
    match = _WHEEL_NAME.fullmatch(wheel.name)
    if match is None or wheel.is_symlink():
        raise RuntimeError(f"feed acquisition returned an unexpected wheel: {wheel.name}")
    try:
        with zipfile.ZipFile(wheel) as archive:
            metadata_path = f"roundtable-{match['version']}.dist-info/METADATA"
            if (
                archive.namelist().count(metadata_path) != 1
                or "roundtable/__init__.py" not in archive.namelist()
                or archive.testzip() is not None
            ):
                raise RuntimeError(
                    "feed wheel is missing or has corrupt Roundtable metadata/content"
                )
            metadata = Parser().parsestr(archive.read(metadata_path).decode("utf-8"))
            if (
                metadata.get("Name", "").lower() != "roundtable"
                or metadata.get("Version") != match["version"]
            ):
                raise RuntimeError("feed wheel distribution name/version does not match Roundtable")
    except (zipfile.BadZipFile, UnicodeError, KeyError) as err:
        raise RuntimeError("feed acquisition returned an invalid Roundtable wheel") from err
    return wheel


def _install_from_feed(
    bootstrap: Bootstrap,
    source: str,
    env: dict[str, str],
    copilot: list[str],
) -> None:
    with tempfile.TemporaryDirectory(prefix="roundtable-acquisition-") as temporary:
        directory = Path(temporary)
        acquisition = directory / "acquisition"
        python = _environment_python(acquisition)
        downloads = directory / "downloads"
        downloads.mkdir()
        _stage("Preparing isolated feed authentication")
        _run(
            _uv_command("venv", "--python", sys.executable, str(acquisition)),
            bootstrap.root,
            env=env,
        )
        _run(
            _uv_command("pip", "install", "--python", str(python), *_ADO_UPDATE_REQUIREMENTS),
            bootstrap.root,
            env=env,
        )
        _stage(f"Downloading the latest Roundtable wheel from {source}")
        _run(
            _download_command(python, source, downloads), bootstrap.root, env=_feed_environment(env)
        )
        wheel = _verify_wheel(downloads)
        _stage("Installing Roundtable from the verified feed wheel")
        _install_candidate(bootstrap, wheel, env, copilot)


def _print_tool_flow(bootstrap: Bootstrap, source: str | None, update_shell: bool) -> None:
    print(
        "Dependency indexes use uv overrides/PIP_INDEX_URL; otherwise resolve pip config when applied."
    )
    _ensure_uv(bootstrap.root, True, {})
    print("If a valid source is configured and feed acquisition succeeds:")
    acquisition = Path("<temporary-acquisition>") / "acquisition"
    python = _environment_python(acquisition)
    _print(_uv_command("venv", "--python", sys.executable, str(acquisition)))
    _print(_uv_command("pip", "install", "--python", str(python), *_ADO_UPDATE_REQUIREMENTS))
    _print(
        _download_command(
            python,
            source or "<configured-roundtable-index>",
            Path("<temporary-acquisition>/downloads"),
        )
    )
    print("Validate exactly one Roundtable wheel, including its distribution name and version.")
    _print(_tool_install_command(Path("<verified-roundtable-wheel>")))
    print("If no source is configured, or feed acquisition/install/verification fails:")
    print("Retain sanitized feed failure evidence and fall back explicitly to this checkout.")
    _print(_tool_install_command(bootstrap.root))
    print("If checkout fallback also fails, report both failures and exit non-zero.")
    _stage("Verifying roundtable and rt after either installation")
    _print(_uv_command("tool", "dir", "--bin"))
    suffix = ".exe" if sys.platform == "win32" else ""
    for name in ("roundtable", "rt"):
        _print([str(Path("<uv-tool-bin>") / f"{name}{suffix}"), "--version"])
    _print(_uv_command("tool", "dir"))
    _stage("Installing Roundtable Copilot plugin")
    _print(
        _plugin_install_command(
            _environment_python(Path("<uv-tool-dir>") / "roundtable"),
            ["<copilot>"],
        )
    )
    _print(
        _registration_command(
            _environment_python(Path("<uv-tool-dir>") / "roundtable"),
            Path("<uv-tool-bin>"),
            None,
            {"<verified-plugin-ownership>": "<json>"},
        )
    )
    if update_shell:
        _stage("Updating shell PATH after successful verification and registration")
        _print(_uv_command("tool", "update-shell"))


def install_tool(
    bootstrap: Bootstrap,
    *,
    ado_updates: bool = False,
    update_source: str | None = None,
    dry_run: bool = False,
    update_shell: bool = True,
) -> None:
    failure = (
        "No Roundtable update source configured (--update-source, ROUNDTABLE_UPDATE_SOURCE, "
        "workspace update.source, or user update.yaml); no feed is guessed or contacted."
    )
    try:
        source = _resolve_update_source(bootstrap.root, update_source, dry_run=dry_run)
    except _InvalidUpdateSource:
        raise
    except OSError as err:
        source = None
        failure = f"Update source resolution failed: {_failure_evidence(err)}"
    if dry_run:
        if source is None:
            print(_safe_text(failure))
        _preflight_copilot(dry_run=True)
        _print_tool_flow(bootstrap, source, update_shell)
        return
    uv_env = _uv_environment(bootstrap.root)
    uv_env["ROUNDTABLE_NO_UPDATE_CHECK"] = "1"
    copilot = _preflight_copilot(dry_run=False)
    _ensure_uv(bootstrap.root, dry_run, uv_env)
    if source is not None:
        try:
            _install_from_feed(bootstrap, source, uv_env, copilot)
        except (OSError, RuntimeError, subprocess.SubprocessError) as err:
            failure = f"Configured-feed installation failed: {_failure_evidence(err, env=uv_env)}"
        else:
            failure = ""
    if failure:
        print(_safe_text(failure), file=sys.stderr)
        _stage("Falling back to installation from this checkout")
        _stage("Installing Roundtable from this checkout")
        try:
            _install_candidate(bootstrap, bootstrap.root, uv_env, copilot)
        except (OSError, RuntimeError, subprocess.SubprocessError) as err:
            raise RuntimeError(
                f"{_safe_text(failure, env=uv_env)}\n"
                f"Checkout fallback failed: {_failure_evidence(err, env=uv_env)}"
            ) from None
    if update_shell:
        _stage("Updating shell PATH")
        _run(_uv_command("tool", "update-shell"), bootstrap.root, env=uv_env)
        print("Open a new terminal if roundtable is not yet on PATH in this one.")


def install_contributor(
    bootstrap: Bootstrap,
    *,
    dry_run: bool = False,
    force: bool = False,
) -> None:
    _stage("Preparing contributor environment")
    environment = bootstrap.environment
    if force and environment.exists():
        marker = environment / _MARKER
        if not marker.is_file():
            raise RuntimeError(f"refusing to remove unowned environment: {environment}")
        if not dry_run:
            shutil.rmtree(environment)
    if environment.exists() and not bootstrap.python.is_file() and not (force and dry_run):
        raise RuntimeError(
            f"{environment} exists but is not a compatible virtual environment; "
            "move it aside or recreate it explicitly"
        )
    create_environment = not bootstrap.python.is_file() or (force and dry_run)
    if create_environment:
        _run_or_print(
            [sys.executable, "-m", "venv", str(environment)],
            bootstrap.root,
            dry_run,
        )
    target = f"{bootstrap.root}[dev,lint,types]"
    if dry_run:
        _print([*bootstrap.pip, "install", target])
        return
    if create_environment:
        (environment / _MARKER).write_text(
            "owned by scripts/bootstrap.py\n",
            encoding="utf-8",
        )
    _run([*bootstrap.pip, "install", target], bootstrap.root)
    print(f"Prepared contributor environment in {environment}")


def install(
    bootstrap: Bootstrap,
    *,
    contributor: bool = False,
    ado_updates: bool = False,
    update_source: str | None = None,
    dry_run: bool = False,
    force: bool = False,
    update_shell: bool = True,
) -> None:
    if contributor:
        if ado_updates or update_source is not None:
            raise RuntimeError(
                "--ado-updates/--update-source cannot be combined with --contributor"
            )
        install_contributor(bootstrap, dry_run=dry_run, force=force)
        return
    install_tool(
        bootstrap,
        ado_updates=ado_updates,
        update_source=update_source,
        dry_run=dry_run,
        update_shell=update_shell,
    )


def uninstall_tool(root: Path, *, dry_run: bool) -> None:
    environment = dict(os.environ)
    if not _uv_available(root, environment):
        raise RuntimeError("uv is unavailable in this Python; use the original bootstrap Python")
    prefix = _locate_tool_directory(root, environment) / "roundtable"
    binaries = _locate_tool_bin(root, environment)
    command = [
        sys.executable,
        "-B",
        str(Path(__file__).resolve().parent.parent / "roundtable" / "_update_helper.py"),
        "--uninstall-tool",
        str(prefix),
        "--manager-python",
        sys.executable,
        "--tool-bin",
        str(binaries),
    ]
    if dry_run:
        command.append("--dry-run")
    _run(command, root, env=environment, timeout=1200)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--contributor",
        action="store_true",
        help="create or reuse checkout-local .venv with dev, lint, and type extras",
    )
    parser.add_argument(
        "--ado-updates",
        action="store_true",
        help="compatibility option; managed installations always include feed updater support",
    )
    parser.add_argument(
        "--update-source",
        default=None,
        help="prefer and persist this PyPI simple-index URL for installation and future updates",
    )
    parser.add_argument(
        "--dry-run", action="store_true", help="print changes without applying them"
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="with --contributor, recreate only a bootstrap-owned .venv",
    )
    parser.add_argument(
        "--no-update-shell",
        action="store_true",
        help="do not add the uv tool executable directory to future shell PATH",
    )
    parser.add_argument(
        "--uninstall",
        action="store_true",
        help="safely remove a user tool, including older releases",
    )
    parser.add_argument("--yes", "-y", action="store_true", help="confirm user-tool removal")
    args = parser.parse_args(argv)
    if args.uninstall and (
        args.contributor
        or args.ado_updates
        or args.update_source
        or args.force
        or args.no_update_shell
    ):
        parser.error("--uninstall cannot be combined with installation options")
    if args.uninstall and not args.yes and not args.dry_run:
        parser.error("inspect with --uninstall --dry-run, then confirm with --uninstall --yes")
    try:
        root = repository_root()
        _stage("Checking Python")
        validate_python(root)
        if args.uninstall:
            uninstall_tool(root, dry_run=args.dry_run)
            return 0
        install(
            resolve_bootstrap(root),
            contributor=args.contributor,
            ado_updates=args.ado_updates,
            update_source=args.update_source,
            dry_run=args.dry_run,
            force=args.force,
            update_shell=not args.no_update_shell,
        )
    except (OSError, RuntimeError, subprocess.SubprocessError) as err:
        evidence = (
            _failure_evidence(err)
            if isinstance(err, subprocess.SubprocessError)
            else _safe_text(err)
        )
        print(f"bootstrap: {evidence}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
