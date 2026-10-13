from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from roundtable import _update_support as support
from scripts import bootstrap

SOURCE = "https://packages.example/simple/"
PLUGIN = {
    "marketplace": "roundtable-local",
    "plugin": "roundtable",
    "path": "C:\\state\\copilot-marketplace",
    "version": "4.9.0",
    "contentHash": "a" * 64,
    "copilotCommand": '["copilot"]',
    "registeredPath": "C:\\state\\copilot-marketplace",
}


def test_documented_script_path_imports_checkout_package(tmp_path: Path) -> None:
    script = Path(bootstrap.__file__).resolve()
    probe = (
        "import runpy, sys; from pathlib import Path; "
        "runpy.run_path(sys.argv[1], run_name='_bootstrap_probe'); "
        "assert sys.path[0] == str(Path(sys.argv[1]).resolve().parent.parent); "
        "import roundtable.copilot_plugin"
    )

    result = subprocess.run(
        [sys.executable, "-I", "-c", probe, str(script)],
        cwd=tmp_path,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr


def _project(tmp_path: Path) -> Path:
    tmp_path.mkdir(parents=True, exist_ok=True)
    (tmp_path / "pyproject.toml").write_text(
        '[project]\nrequires-python = ">=3.12"\n',
        encoding="utf-8",
    )
    return tmp_path


@pytest.fixture(autouse=True)
def _isolate_user_settings(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        bootstrap.os,
        "environ",
        {
            "HOME": str(tmp_path / "home"),
            "USERPROFILE": str(tmp_path / "home"),
            "LOCALAPPDATA": str(tmp_path / "local"),
        },
    )
    monkeypatch.setattr(bootstrap, "_lifecycle_support", lambda: support)
    monkeypatch.setattr(support, "state_directory", lambda: tmp_path / "isolated-state")
    monkeypatch.setattr(
        bootstrap,
        "_user_update_path",
        lambda: tmp_path / "user-settings" / "update.yaml",
    )
    monkeypatch.setattr(bootstrap, "_preflight_copilot", lambda *, dry_run: ["copilot"])
    monkeypatch.setattr(
        bootstrap,
        "_install_copilot_plugin",
        lambda root, python, copilot, env: dict(PLUGIN),
    )


def _tool_bin(tmp_path: Path, platform: str) -> Path:
    tool_bin = tmp_path / "uv tools"
    tool_bin.mkdir()
    suffix = ".exe" if platform == "win32" else ""
    for name in ("roundtable", "rt"):
        (tool_bin / f"{name}{suffix}").write_text("", encoding="utf-8")
    environment = tmp_path / "tool environments" / "roundtable"
    python = environment / ("Scripts/python.exe" if platform == "win32" else "bin/python")
    python.parent.mkdir(parents=True)
    python.write_text("", encoding="utf-8")
    return tool_bin


def _wheel(
    directory: Path,
    *,
    filename: str = "roundtable-1.2.3-py3-none-any.whl",
    name: str = "roundtable",
    version: str = "1.2.3",
) -> Path:
    wheel = directory / filename
    with zipfile.ZipFile(wheel, "w") as archive:
        archive.writestr("roundtable/__init__.py", "")
        archive.writestr(
            "roundtable-1.2.3.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        )
        archive.writestr(
            "roundtable-1.2.3.dist-info/WHEEL",
            "Wheel-Version: 1.0\nGenerator: test\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        )
    return wheel


def _recording_run(monkeypatch, tool_bin: Path, *, uv_available: bool = True, handler=None):
    calls: list[tuple[list[str], dict[str, object]]] = []

    def run(command, **kwargs):
        command = list(command)
        calls.append((command, kwargs))
        if handler is not None and (result := handler(command, kwargs)):
            return result
        if command[-2:] == ["uv", "--version"]:
            return SimpleNamespace(returncode=0 if uv_available else 1, stdout="")
        if command[-3:] == ["tool", "dir", "--bin"]:
            return SimpleNamespace(returncode=0, stdout=f"{tool_bin}\n")
        if command[-2:] == ["tool", "dir"]:
            return SimpleNamespace(
                returncode=0, stdout=f"{tool_bin.parent / 'tool environments'}\n"
            )
        if command[1:4] == ["-m", "pip", "download"]:
            _wheel(Path(command[command.index("--dest") + 1]))
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(subprocess, "run", run)
    return calls


@pytest.mark.parametrize("platform", ("win32", "linux", "darwin"))
@pytest.mark.parametrize("layer", ("argument", "environment", "workspace", "user"))
def test_feed_selection_installs_one_verified_artifact(tmp_path, monkeypatch, platform, layer):
    root = _project(tmp_path / "repo")
    monkeypatch.setattr(sys, "platform", platform)
    tool_bin = _tool_bin(tmp_path, platform)
    sources = {
        "argument": SOURCE,
        "environment": "https://environment.example/simple/",
        "workspace": "https://workspace.example/simple/",
        "user": "https://saved.example/simple/",
    }
    user_path = bootstrap._user_update_path()
    user_path.parent.mkdir()
    user_path.write_text(
        "# Roundtable updater settings; this file contains no credentials.\n"
        f'source: "{sources["user"]}"\n',
        encoding="utf-8",
    )
    if layer != "user":
        (root / "roundtable.yaml").write_text(
            f'update:\n  source: "{sources["workspace"]}"\n', encoding="utf-8"
        )
    if layer in ("argument", "environment"):
        monkeypatch.setenv("ROUNDTABLE_UPDATE_SOURCE", sources["environment"])
    calls = _recording_run(monkeypatch, tool_bin)

    bootstrap.install(
        bootstrap.resolve_bootstrap(root),
        update_source=sources["argument"] if layer == "argument" else None,
    )

    download = next(command for command, _ in calls if command[1:4] == ["-m", "pip", "download"])
    destination = Path(download[download.index("--dest") + 1])
    assert download == bootstrap._download_command(Path(download[0]), sources[layer], destination)
    installs = [command for command, _ in calls if command[3:5] == ["tool", "install"]]
    assert installs == [
        bootstrap._tool_install_command(destination / "roundtable-1.2.3-py3-none-any.whl")
    ]
    registration = [command for command, _ in calls if command[1:3] == ["-I", "-c"]]
    assert len(registration) == 1
    assert registration[0][0] == str(
        bootstrap._environment_python(tool_bin.parent / "tool environments" / "roundtable")
    )
    assert not destination.exists()


@pytest.mark.parametrize("stage", ("venv", "auth", "download", "install", "registration"))
def test_feed_failure_installs_and_registers_checkout(tmp_path, monkeypatch, stage):
    root = _project(tmp_path)
    tool_bin = _tool_bin(tmp_path, sys.platform)
    failed = False

    def handler(command, _kwargs):
        nonlocal failed
        matches = {
            "venv": command[3:4] == ["venv"],
            "auth": command[3:5] == ["pip", "install"],
            "download": command[1:4] == ["-m", "pip", "download"],
            "install": command[3:5] == ["tool", "install"],
            "registration": command[1:3] == ["-I", "-c"],
        }[stage]
        if matches and not failed:
            failed = True
            raise subprocess.CalledProcessError(7, command)

    calls = _recording_run(monkeypatch, tool_bin, handler=handler)
    bootstrap.install(bootstrap.resolve_bootstrap(root), update_source=SOURCE)

    installs = [command for command, _ in calls if command[3:5] == ["tool", "install"]]
    assert failed
    assert installs[-1] == bootstrap._tool_install_command(root.resolve())
    assert calls[-2][0][1:3] == ["-I", "-c"]
    assert calls[-1][0] == bootstrap._uv_command("tool", "update-shell")


def test_acquisition_authentication_precedes_download_with_isolated_indexes(tmp_path, monkeypatch):
    root = _project(tmp_path)
    tool_bin = _tool_bin(tmp_path, sys.platform)
    inherited = {
        "HOME": str(tmp_path / "home"),
        "USERPROFILE": str(tmp_path / "home"),
        "LOCALAPPDATA": str(tmp_path / "local"),
        "PIP_INDEX_URL": "https://dependencies.example/simple/",
        "PIP_EXTRA_INDEX_URL": "https://unintended.example/simple/",
        "PIP_FIND_LINKS": "https://unintended.example/wheels/",
        "PIP_PRE": "1",
        "PIP_CONSTRAINT": "constraints.txt",
        "PIP_CONFIG_FILE": str(tmp_path / "pip.ini"),
        "HTTPS_PROXY": "http://proxy.example:8080",
    }
    monkeypatch.setattr(bootstrap.os, "environ", inherited.copy())
    calls = _recording_run(monkeypatch, tool_bin)

    bootstrap.install(bootstrap.resolve_bootstrap(root), update_source=SOURCE)

    commands = [command for command, _ in calls]
    download, kwargs = next(call for call in calls if call[0][1:4] == ["-m", "pip", "download"])
    auth = bootstrap._uv_command(
        "pip", "install", "--python", download[0], "pip", "keyring", "artifacts-keyring"
    )
    assert commands.index(auth) < commands.index(download)
    assert kwargs["env"] == {
        "HOME": inherited["HOME"],
        "USERPROFILE": inherited["USERPROFILE"],
        "LOCALAPPDATA": inherited["LOCALAPPDATA"],
        "HTTPS_PROXY": inherited["HTTPS_PROXY"],
        "UV_DEFAULT_INDEX": inherited["PIP_INDEX_URL"],
        "ROUNDTABLE_NO_UPDATE_CHECK": "1",
        "PIP_CONFIG_FILE": bootstrap.os.devnull,
        "PIP_NO_INPUT": "1",
        "PIP_KEYRING_PROVIDER": "import",
        "PIP_DISABLE_PIP_VERSION_CHECK": "1",
        "ARTIFACTS_KEYRING_NONINTERACTIVE_MODE": "true",
    }
    assert bootstrap.os.environ == inherited


@pytest.mark.parametrize("source", (None, SOURCE))
def test_dry_run_leaves_settings_and_checkout_unchanged(tmp_path, monkeypatch, source):
    root = _project(tmp_path)
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("unexpected subprocess"))
    monkeypatch.setattr(
        tempfile, "TemporaryDirectory", lambda *a, **kw: pytest.fail("unexpected acquisition")
    )

    bootstrap.install(bootstrap.resolve_bootstrap(root), update_source=source, dry_run=True)

    assert {path: path.read_bytes() for path in root.rglob("*") if path.is_file()} == before
    assert not bootstrap._user_update_path().exists()


def test_failed_feed_and_checkout_return_failure_without_shell_mutation(tmp_path, monkeypatch):
    root = _project(tmp_path)
    tool_bin = _tool_bin(tmp_path, sys.platform)

    def handler(command, _kwargs):
        if command[3:5] == ["tool", "install"]:
            raise subprocess.CalledProcessError(9, command)

    calls = _recording_run(monkeypatch, tool_bin, handler=handler)
    monkeypatch.setattr(bootstrap, "repository_root", lambda: root)

    assert bootstrap.main(["--update-source", SOURCE]) == 1
    assert len([command for command, _ in calls if command[3:5] == ["tool", "install"]]) == 2
    assert len([command for command, _ in calls if command[-2:] == ["tool", "update-shell"]]) == 0


def test_pip_default_index_is_propagated_to_uv(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(
        bootstrap.os, "environ", {"PIP_INDEX_URL": "https://packages.example/simple"}
    )

    env = bootstrap._uv_environment(tmp_path)

    assert env["UV_DEFAULT_INDEX"] == "https://packages.example/simple"


def test_propagated_index_reaches_uv_tool_install(tmp_path: Path, monkeypatch) -> None:
    root = _project(tmp_path)
    tool_bin = _tool_bin(tmp_path, sys.platform)
    monkeypatch.setattr(
        bootstrap.os,
        "environ",
        {
            "HOME": str(tmp_path / "home"),
            "USERPROFILE": str(tmp_path / "home"),
            "LOCALAPPDATA": str(tmp_path / "local"),
            "PIP_INDEX_URL": "https://packages.example/simple",
        },
    )
    calls = _recording_run(monkeypatch, tool_bin)

    bootstrap.install(bootstrap.resolve_bootstrap(root))

    _, kwargs = next(call for call in calls if call[0][3:5] == ["tool", "install"])
    assert kwargs["env"]["UV_DEFAULT_INDEX"] == "https://packages.example/simple"


@pytest.mark.parametrize("override", bootstrap._UV_INDEX_OVERRIDES)
def test_uv_index_override_takes_precedence(
    tmp_path: Path,
    monkeypatch,
    override: str,
) -> None:
    monkeypatch.setattr(
        bootstrap.os,
        "environ",
        {
            "PIP_INDEX_URL": "https://pip.example/simple",
            override: "https://uv.example/simple",
        },
    )

    env = bootstrap._uv_environment(tmp_path)

    assert env[override] == "https://uv.example/simple"
    assert env.get("UV_DEFAULT_INDEX") != "https://pip.example/simple"


def test_pip_config_default_index_is_propagated_cross_platform(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.setattr(bootstrap.os, "environ", {})
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, **kwargs: SimpleNamespace(
            returncode=0,
            stdout="https://configured.example/simple\n",
        ),
    )

    env = bootstrap._uv_environment(tmp_path)

    assert env["UV_DEFAULT_INDEX"] == "https://configured.example/simple"


def test_no_pip_index_leaves_uv_index_unset(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(bootstrap.os, "environ", {})
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, **kwargs: SimpleNamespace(returncode=1, stdout=""),
    )

    env = bootstrap._uv_environment(tmp_path)

    assert all(name not in env for name in bootstrap._UV_INDEX_OVERRIDES)


def test_missing_uv_is_installed_in_current_python_user_environment(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root = _project(tmp_path)
    tool_bin = _tool_bin(tmp_path, sys.platform)
    calls = _recording_run(monkeypatch, tool_bin, uv_available=False)

    bootstrap.install(bootstrap.resolve_bootstrap(root))

    commands = [call[0] for call in calls]
    assert [
        sys.executable,
        "-m",
        "pip",
        "install",
        "--user",
        "--upgrade",
        "uv",
    ] in commands
    assert commands.count([sys.executable, "-m", "uv", "--version"]) == 2


def test_default_rerun_always_replaces_existing_tool(tmp_path: Path, monkeypatch) -> None:
    root = _project(tmp_path)
    tool_bin = _tool_bin(tmp_path, sys.platform)
    calls = _recording_run(monkeypatch, tool_bin)

    bootstrap.install(bootstrap.resolve_bootstrap(root))
    bootstrap.install(bootstrap.resolve_bootstrap(root))

    installs = [command for command, _ in calls if command[3:5] == ["tool", "install"]]
    assert len(installs) == 2
    assert all("--force" in command for command in installs)


def test_no_update_shell_skips_only_shell_modification(tmp_path: Path, monkeypatch) -> None:
    root = _project(tmp_path)
    tool_bin = _tool_bin(tmp_path, sys.platform)
    calls = _recording_run(monkeypatch, tool_bin)

    bootstrap.install(bootstrap.resolve_bootstrap(root), update_shell=False)

    commands = [call[0] for call in calls]
    assert [sys.executable, "-m", "uv", "tool", "update-shell"] not in commands
    assert [
        str(tool_bin / ("roundtable.exe" if sys.platform == "win32" else "roundtable")),
        "--version",
    ] in commands


def test_missing_installed_console_script_is_an_error(tmp_path: Path, monkeypatch) -> None:
    root = _project(tmp_path)
    tool_bin = tmp_path / "empty tool bin"
    tool_bin.mkdir()
    _recording_run(monkeypatch, tool_bin)

    with pytest.raises(RuntimeError, match="did not create"):
        bootstrap.install(bootstrap.resolve_bootstrap(root))


def test_empty_or_relative_uv_tool_bin_is_rejected(tmp_path: Path, monkeypatch) -> None:
    root = _project(tmp_path)

    def run(command, **_kwargs):
        if list(command)[-3:] == ["tool", "dir", "--bin"]:
            return SimpleNamespace(returncode=0, stdout="relative-bin\n")
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(subprocess, "run", run)

    with pytest.raises(RuntimeError, match="non-absolute"):
        bootstrap.install(bootstrap.resolve_bootstrap(root))


def test_default_dry_run_prints_cross_platform_uv_flow_without_changes(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    root = tmp_path / "repo with spaces"
    root.mkdir()
    root = _project(root)
    monkeypatch.setattr(bootstrap, "_uv_available", lambda _root, _env: False)

    bootstrap.install(bootstrap.resolve_bootstrap(root), dry_run=True)

    output = capsys.readouterr().out
    assert "pip install --user --upgrade uv" in output
    assert "uv tool install --force" in output
    assert "uv tool update-shell" in output
    assert "uv tool dir --bin" in output
    assert "roundtable" in output and "rt" in output
    assert not (root / ".venv").exists()


def test_default_install_prints_minimal_stages(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    root = _project(tmp_path)
    tool_bin = _tool_bin(tmp_path, sys.platform)
    _recording_run(monkeypatch, tool_bin)

    bootstrap.install(bootstrap.resolve_bootstrap(root))

    output = capsys.readouterr().out
    assert "==> Checking uv" in output
    assert "==> Installing Roundtable from this checkout" in output
    assert "==> Updating shell PATH" in output
    assert "==> Verifying roundtable and rt" in output


def test_ado_updates_cannot_be_combined_with_contributor(tmp_path: Path) -> None:
    root = _project(tmp_path)

    with pytest.raises(RuntimeError, match="cannot be combined"):
        bootstrap.install(
            bootstrap.resolve_bootstrap(root),
            contributor=True,
            ado_updates=True,
            update_source=SOURCE,
        )


def test_ado_updates_persists_source_for_repeated_installs(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root = _project(tmp_path / "repo")
    user_path = tmp_path / "config" / "update.yaml"
    tool_bin = _tool_bin(tmp_path, sys.platform)
    calls = _recording_run(monkeypatch, tool_bin)
    monkeypatch.setattr(bootstrap, "_user_update_path", lambda: user_path)

    bootstrap.install(
        bootstrap.resolve_bootstrap(root),
        ado_updates=True,
        update_source=SOURCE,
    )
    bootstrap.install(bootstrap.resolve_bootstrap(root), ado_updates=True)

    assert bootstrap._read_owned_update_source(user_path) == SOURCE
    downloads = [command for command, _ in calls if command[1:4] == ["-m", "pip", "download"]]
    assert len(downloads) == 2
    assert all(command[command.index("--index-url") + 1] == SOURCE for command in downloads)
    assert user_path.read_text(encoding="utf-8") == (
        f'# Roundtable updater settings; this file contains no credentials.\nsource: "{SOURCE}"\n'
    )


def test_ado_updates_dry_run_shows_write_without_mutating(
    tmp_path: Path,
    monkeypatch,
    capsys,
) -> None:
    root = _project(tmp_path / "repo")
    user_path = tmp_path / "config" / "update.yaml"
    monkeypatch.setattr(bootstrap, "_user_update_path", lambda: user_path)
    monkeypatch.setattr(bootstrap, "_uv_available", lambda _root, _env: True)

    bootstrap.install(
        bootstrap.resolve_bootstrap(root),
        ado_updates=True,
        update_source=SOURCE,
        dry_run=True,
    )

    output = capsys.readouterr().out
    assert f"Would atomically write {user_path}" in output
    assert SOURCE in output
    assert not user_path.exists()


@pytest.mark.parametrize(
    "source",
    ("", "C:\\feed\\simple", "file:///feed/simple/", "https://user:pat@example/simple/"),
)
def test_ado_updates_rejects_invalid_source(tmp_path: Path, monkeypatch, source: str) -> None:
    root = _project(tmp_path)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_args, **_kwargs: pytest.fail("invalid source reached a subprocess"),
    )

    with pytest.raises(RuntimeError):
        bootstrap.install(
            bootstrap.resolve_bootstrap(root),
            ado_updates=True,
            update_source=source,
        )


def test_persisting_update_source_does_not_modify_workspace_settings(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root = _project(tmp_path / "repo")
    workspace = root / "roundtable.yaml"
    workspace.write_text("concurrency: 4\n", encoding="utf-8")
    before = workspace.read_bytes()
    user_path = tmp_path / "config" / "update.yaml"
    monkeypatch.setattr(bootstrap, "_user_update_path", lambda: user_path)

    bootstrap._resolve_update_source(root, SOURCE, dry_run=False)

    assert workspace.read_bytes() == before
    assert bootstrap._read_owned_update_source(user_path) == SOURCE


@pytest.mark.parametrize(
    "document",
    (
        f"update:\n  source: {SOURCE}\n",
        f'update: {{source: "{SOURCE}"}}\n',
        f"update: {{source: '{SOURCE}', automatic: true}}\n",
    ),
)
def test_workspace_update_source_accepts_supported_yaml_mappings(
    tmp_path: Path, document: str
) -> None:
    root = _project(tmp_path / "repo")
    (root / "roundtable.yaml").write_text(document, encoding="utf-8")

    assert bootstrap._workspace_update_source(root) == SOURCE


def test_invalid_environment_source_is_not_silently_replaced_by_a_lower_priority_feed(
    tmp_path: Path, monkeypatch
) -> None:
    root = _project(tmp_path / "repo")
    (root / "roundtable.yaml").write_text(f"update:\n  source: {SOURCE}\n", encoding="utf-8")
    monkeypatch.setenv("ROUNDTABLE_UPDATE_SOURCE", "")
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_args, **_kwargs: pytest.fail("invalid source reached a subprocess"),
    )

    with pytest.raises(RuntimeError, match="ROUNDTABLE_UPDATE_SOURCE must not be blank"):
        bootstrap.install(bootstrap.resolve_bootstrap(root))


def test_missing_installed_interpreter_is_not_registered_and_reports_failure(
    tmp_path: Path, monkeypatch
) -> None:
    root = _project(tmp_path / "repo")
    tool_bin = _tool_bin(tmp_path, sys.platform)
    python = bootstrap._environment_python(tool_bin.parent / "tool environments" / "roundtable")
    python.unlink()
    calls = _recording_run(monkeypatch, tool_bin)

    with pytest.raises(RuntimeError, match="did not create its interpreter"):
        bootstrap.install(bootstrap.resolve_bootstrap(root))

    assert not any(command[1:3] == ["-I", "-c"] for command, _ in calls)
    assert not any(command[-2:] == ["tool", "update-shell"] for command, _ in calls)


def test_plugin_registration_failure_restores_runtime_record_and_legacy_skills(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root = _project(tmp_path / "repo")
    tool_bin = _tool_bin(tmp_path, sys.platform)
    prefix = tool_bin.parent / "tool environments" / "roundtable"
    (prefix / "preserved.txt").write_text("old runtime", encoding="utf-8")
    directory = support.installation_directory(prefix)
    record_path = directory / "installation.json"
    old_record = {
        "schemaVersion": 1,
        "prefix": str(prefix),
        "version": "4.8.1",
        "pending": None,
    }
    support.write_json(record_path, old_record)
    home = tmp_path / "home"
    legacy = home / ".copilot" / "skills" / "roundtable-review"
    legacy.mkdir(parents=True)
    (legacy / "SKILL.md").write_text("legacy", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    _recording_run(monkeypatch, tool_bin)

    def install_plugin(*args, **kwargs):
        shutil.rmtree(legacy)
        return dict(PLUGIN)

    monkeypatch.setattr(bootstrap, "_install_copilot_plugin", install_plugin)
    monkeypatch.setattr(
        bootstrap,
        "_register_managed_installation",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("registration failed")),
    )

    with pytest.raises(RuntimeError, match="registration failed"):
        bootstrap._install_candidate(
            bootstrap.resolve_bootstrap(root),
            root,
            {},
            ["copilot"],
        )

    assert (prefix / "preserved.txt").read_text(encoding="utf-8") == "old runtime"
    assert support.read_json(record_path) == old_record
    assert (legacy / "SKILL.md").read_text(encoding="utf-8") == "legacy"


def test_legacy_cleanup_failure_restores_skills_and_runtime_artifacts(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root = _project(tmp_path / "repo")
    tool_bin = _tool_bin(tmp_path, sys.platform)
    prefix = tool_bin.parent / "tool environments" / "roundtable"
    (prefix / "preserved.txt").write_text("old runtime", encoding="utf-8")
    directory = support.installation_directory(prefix)
    record_path = directory / "installation.json"
    old_record = {
        "schemaVersion": 1,
        "prefix": str(prefix),
        "version": "4.8.1",
        "pending": None,
    }
    support.write_json(record_path, old_record)
    home = tmp_path / "home"
    legacy_skill = home / ".copilot" / "skills" / "roundtable-review"
    legacy_skill.mkdir(parents=True)
    (legacy_skill / "SKILL.md").write_text("legacy skill", encoding="utf-8")
    legacy_runtimes = [
        prefix.parent / f".roundtable-damaged-{'a' * 32}",
        prefix.parent / f".roundtable-rollback-{'b' * 32}-failed",
    ]
    for index, path in enumerate(legacy_runtimes):
        path.mkdir()
        (path / "marker.txt").write_text(f"legacy runtime {index}", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    _recording_run(monkeypatch, tool_bin)
    remove_path = bootstrap._remove_path
    failed = False

    def fail_during_cleanup(path: Path) -> None:
        nonlocal failed
        if path == legacy_runtimes[1] and not failed:
            failed = True
            raise OSError("cleanup failed")
        remove_path(path)

    monkeypatch.setattr(bootstrap, "_remove_path", fail_during_cleanup)

    with pytest.raises(OSError, match="cleanup failed"):
        bootstrap._install_candidate(
            bootstrap.resolve_bootstrap(root),
            root,
            {},
            ["copilot"],
        )

    assert failed
    assert (prefix / "preserved.txt").read_text(encoding="utf-8") == "old runtime"
    assert support.read_json(record_path) == old_record
    assert (legacy_skill / "SKILL.md").read_text(encoding="utf-8") == "legacy skill"
    for index, path in enumerate(legacy_runtimes):
        assert (path / "marker.txt").read_text(encoding="utf-8") == f"legacy runtime {index}"


def test_bootstrap_migrates_known_legacy_skills_and_preserves_unrelated_content(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root = _project(tmp_path / "repo")
    tool_bin = _tool_bin(tmp_path, sys.platform)
    home = tmp_path / "home"
    skills = home / ".copilot" / "skills"
    legacy = [
        skills / "roundtable-review",
        skills / ".roundtable-review-backup",
        skills / ".roundtable-review-deadbeef",
        skills / "roundtable-review-update-failed-run",
        skills / ".roundtable-review-uninstall-old",
        skills / "roundtable-evaluation-pr",
        skills / "inspectorx-review",
    ]
    for path in legacy:
        path.mkdir(parents=True)
        (path / "SKILL.md").write_text("legacy", encoding="utf-8")
    custom = tmp_path / "custom-skills" / "roundtable-review"
    custom.mkdir(parents=True)
    (custom / "SKILL.md").write_text("custom legacy", encoding="utf-8")
    unrelated = skills / "roundtable-personal"
    unrelated.mkdir(parents=True)
    (unrelated / "SKILL.md").write_text("keep", encoding="utf-8")
    prefix = tool_bin.parent / "tool environments" / "roundtable"
    legacy_runtimes = [
        prefix.parent / f".roundtable-damaged-{'a' * 32}",
        prefix.parent / f".roundtable-rollback-{'b' * 32}-failed",
    ]
    for path in legacy_runtimes:
        path.mkdir()
    unrelated_runtime = prefix.parent / ".roundtable-personal"
    unrelated_runtime.mkdir()
    registry = support.legacy_skill_registry()
    support.write_json(
        registry,
        {"schemaVersion": 1, "destinations": [str(custom.resolve())]},
    )
    registry.with_suffix(".lock").write_text("", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    _recording_run(monkeypatch, tool_bin)

    bootstrap.install(bootstrap.resolve_bootstrap(root))

    assert not any(path.exists() for path in [*legacy, custom])
    assert not any(path.exists() for path in legacy_runtimes)
    assert (unrelated / "SKILL.md").read_text(encoding="utf-8") == "keep"
    assert unrelated_runtime.exists()
    assert not registry.exists()
    assert not registry.with_suffix(".lock").exists()


@pytest.mark.parametrize(
    "indexes",
    (
        "private=https://dependencies.example/simple/",
        "https://first.example/simple/ https://second.example/simple/",
    ),
)
def test_uv_named_or_multiple_indexes_remain_manager_configuration(
    tmp_path: Path, monkeypatch, indexes: str
) -> None:
    root = _project(tmp_path / "repo")
    tool_bin = _tool_bin(tmp_path, sys.platform)
    monkeypatch.setenv("UV_INDEX", indexes)
    calls = _recording_run(monkeypatch, tool_bin)

    bootstrap.install(bootstrap.resolve_bootstrap(root), update_source=SOURCE)

    for command, kwargs in calls:
        if command[3:5] in (["pip", "install"], ["tool", "install"]):
            assert kwargs["env"]["UV_INDEX"] == indexes
    registration = next(command for command, _ in calls if command[1:3] == ["-I", "-c"])
    assert registration[-2] == ""
    assert json.loads(registration[-1]) == PLUGIN
    assert bootstrap._uv_command("tool", "update-shell") in [command for command, _ in calls]


@pytest.mark.parametrize("directory", ("", "relative-tool-dir"))
def test_invalid_uv_environment_directory_is_not_used_for_registration(
    tmp_path: Path, monkeypatch, directory: str
) -> None:
    root = _project(tmp_path / "repo")
    tool_bin = _tool_bin(tmp_path, sys.platform)

    def handler(command, _kwargs):
        if command[-2:] == ["tool", "dir"]:
            return SimpleNamespace(returncode=0, stdout=directory)
        return None

    calls = _recording_run(monkeypatch, tool_bin, handler=handler)

    with pytest.raises(RuntimeError, match="non-absolute tool environment directory"):
        bootstrap.install(bootstrap.resolve_bootstrap(root))

    assert not any(command[1:3] == ["-I", "-c"] for command, _ in calls)


def test_invalid_owned_source_json_fails_before_network(tmp_path: Path, monkeypatch) -> None:
    root = _project(tmp_path / "repo")
    user_path = bootstrap._user_update_path()
    user_path.parent.mkdir()
    user_path.write_text(
        '# Roundtable updater settings; this file contains no credentials.\nsource: "bad\\z"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_args, **_kwargs: pytest.fail("invalid settings contacted network"),
    )

    with pytest.raises(RuntimeError, match="settings are malformed"):
        bootstrap.install(bootstrap.resolve_bootstrap(root))


def test_contributor_creates_local_environment_with_all_extras(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root = _project(tmp_path)
    resolved = bootstrap.resolve_bootstrap(root)
    calls: list[list[str]] = []

    def run(command, **_kwargs):
        command = list(command)
        calls.append(command)
        if command[1:3] == ["-m", "venv"]:
            resolved.python.parent.mkdir(parents=True)
            resolved.python.write_text("", encoding="utf-8")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(subprocess, "run", run)

    bootstrap.install(resolved, contributor=True)

    assert [sys.executable, "-m", "venv", str(resolved.environment)] in calls
    assert [*resolved.pip, "install", f"{root.resolve()}[dev,lint,types]"] in calls
    assert (resolved.environment / bootstrap._MARKER).is_file()


def test_contributor_reuses_environment_and_force_requires_ownership(
    tmp_path: Path,
    monkeypatch,
) -> None:
    root = _project(tmp_path)
    resolved = bootstrap.resolve_bootstrap(root)
    resolved.python.parent.mkdir(parents=True)
    resolved.python.write_text("", encoding="utf-8")
    calls: list[list[str]] = []
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda command, **_kwargs: calls.append(list(command)) or SimpleNamespace(returncode=0),
    )

    bootstrap.install(resolved, contributor=True)
    assert all(command[1:3] != ["-m", "venv"] for command in calls)

    with pytest.raises(RuntimeError, match="unowned"):
        bootstrap.install(resolved, contributor=True, force=True)


def test_contributor_force_recreates_owned_environment_dry_run(
    tmp_path: Path,
    capsys,
) -> None:
    root = _project(tmp_path)
    resolved = bootstrap.resolve_bootstrap(root)
    resolved.environment.mkdir()
    (resolved.environment / bootstrap._MARKER).write_text("owned\n", encoding="utf-8")

    bootstrap.install(resolved, contributor=True, force=True, dry_run=True)

    output = capsys.readouterr().out
    assert "-m venv" in output
    assert "dev,lint,types" in output
    assert resolved.environment.exists()


def test_validate_python_rejects_unsupported_interpreter(tmp_path: Path, monkeypatch) -> None:
    root = _project(tmp_path)
    monkeypatch.setattr(sys, "version_info", (3, 11, 9))

    with pytest.raises(RuntimeError, match=r"requires Python 3\.12"):
        bootstrap.validate_python(root)
