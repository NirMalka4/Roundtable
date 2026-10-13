from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import time
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from roundtable import _update_helper as helper
from roundtable import _update_support as support
from roundtable import cli, copilot_plugin, updater

SOURCE = "https://packages.example/simple/"


@pytest.fixture(autouse=True)
def _isolated_state(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    state = tmp_path / "state"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("LOCALAPPDATA", str(state))
    monkeypatch.setenv("XDG_STATE_HOME", str(state))
    monkeypatch.delenv("ROUNDTABLE_NO_UPDATE_CHECK", raising=False)


def _wheel(
    directory: Path,
    name: str,
    version: str,
    payload: dict[str, str],
    requires: tuple[str, ...] = (),
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    normalized = name.replace("-", "_")
    info = f"{normalized}-{version}.dist-info"
    metadata = f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
    metadata += "".join(f"Requires-Dist: {item}\n" for item in requires)
    files = {
        **payload,
        f"{info}/METADATA": metadata,
        f"{info}/WHEEL": (
            "Wheel-Version: 1.0\nGenerator: fixture\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        ),
    }
    files[f"{info}/RECORD"] = "".join(f"{path},,\n" for path in [*files, f"{info}/RECORD"])
    path = directory / f"{normalized}-{version}-py3-none-any.whl"
    with zipfile.ZipFile(path, "w") as archive:
        for entry, text in files.items():
            archive.writestr(entry, text)
    return path


def _runtime_wheel(directory: Path, version: str) -> Path:
    code = (
        "import json, os, sys, time\n"
        "from pathlib import Path\n"
        "def main():\n"
        "    if sys.argv[1:2] == ['hold']:\n"
        "        Path(sys.argv[2]).write_text(json.dumps({'pid': os.getpid()}))\n"
        "        while not Path(sys.argv[3]).exists(): time.sleep(.02)\n"
        "    else:\n"
        f"        print('roundtable {version}')\n"
        "    return 0\n"
        "if __name__ == '__main__': raise SystemExit(main())\n"
    )
    return _wheel(
        directory,
        "roundtable",
        version,
        {
            "roundtable/__init__.py": f"__version__ = '{version}'\n",
            "roundtable/cli.py": code,
            f"roundtable-{version}.dist-info/entry_points.txt": (
                "[console_scripts]\nroundtable = roundtable.cli:main\nrt = roundtable.cli:main\n"
            ),
        },
        ("pip==99.0.0", "keyring==99.0.0", "artifacts-keyring==99.0.0"),
    )


def _tool_bin(tmp_path: Path, monkeypatch) -> tuple[Path, Path, Path]:
    wheels = tmp_path / "wheelhouse"
    _wheel(
        wheels,
        "pip",
        "99.0.0",
        {"pip/__init__.py": "", "pip/__main__.py": "print('dependencies verified')\n"},
    )
    _wheel(wheels, "keyring", "99.0.0", {"keyring/__init__.py": ""})
    _wheel(wheels, "artifacts-keyring", "99.0.0", {"artifacts_keyring/__init__.py": ""})
    old = _runtime_wheel(wheels, "9.0.0")
    target = _runtime_wheel(wheels, "9.0.1")
    tools = tmp_path / "tools"
    binaries = tmp_path / "bin"
    monkeypatch.setenv("UV_TOOL_DIR", str(tools))
    monkeypatch.setenv("UV_TOOL_BIN_DIR", str(binaries))
    monkeypatch.setenv("UV_CACHE_DIR", str(tmp_path / "uv-cache"))
    monkeypatch.setenv("UV_OFFLINE", "true")
    monkeypatch.setenv("UV_FIND_LINKS", str(wheels))
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "uv",
            "tool",
            "install",
            "--force",
            "--python",
            sys.executable,
            "--no-index",
            "--find-links",
            str(wheels),
            str(old),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return tools / "roundtable", binaries, target


def _plugin_descriptor(
    root: Path,
    version: str,
    command: list[str],
    *,
    marker: str | None = None,
) -> dict:
    files = copilot_plugin.packaged_marketplace()
    if marker is not None:
        skill = copilot_plugin.SKILL_FILES["roundtable-review"]
        files[skill] = f"{files[skill]}\n{marker}\n"
    descriptor = copilot_plugin.stage_marketplace(
        files,
        root,
        version=version,
    )
    return {
        **descriptor,
        "copilotCommand": json.dumps(command),
        "registeredPath": str(root.resolve()),
    }


def _owned_runtime(tmp_path: Path, monkeypatch) -> tuple[Path, dict, Path]:
    prefix, binaries, target = _tool_bin(tmp_path, monkeypatch)
    plugin_root = support.state_directory() / "copilot-marketplace"
    plugin = _plugin_descriptor(plugin_root, "9.0.0", ["copilot"])
    record = {
        "schemaVersion": 1,
        "prefix": str(prefix),
        "managerPython": sys.executable,
        "toolBin": str(binaries),
        "dependencyIndex": None,
        "version": "9.0.0",
        "pin": None,
        "pinSource": None,
        "copilotPlugin": plugin,
        "pending": None,
        "lastOperation": None,
    }
    directory = support.installation_directory(prefix)
    support.write_json(directory / "installation.json", record)
    run = directory / "runs" / "fixture"
    run.mkdir(parents=True)
    staged = run / "staged-marketplace"
    target_plugin = copilot_plugin.stage_marketplace(
        copilot_plugin.packaged_marketplace(),
        staged,
        version="9.0.1",
    )
    request = {
        "schemaVersion": 1,
        "currentVersion": "9.0.0",
        "version": "9.0.1",
        "source": SOURCE,
        "sourceLayer": "test",
        "installation": record,
        "plugin": target_plugin,
        "automatic": False,
        "desiredPin": "9.0.1",
        "status": str(run / "status.json"),
        "log": str(run / "update.log"),
        "wheel": str(target),
        "parentPids": [],
    }
    path = run / "request.json"
    support.write_json(path, request)
    return prefix, request, path


def _await(path: Path, predicate, timeout: float = 60) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        data = support.read_json(path)
        if data and predicate(data):
            return data
        time.sleep(0.05)
    pytest.fail(f"timed out waiting for {path}: {support.read_json(path)}")


def test_managed_update_replaces_runtime_and_live_marketplace(tmp_path, monkeypatch):
    prefix, request, path = _owned_runtime(tmp_path, monkeypatch)

    assert helper._managed_main(path) == 0, Path(request["log"]).read_text()

    record = support.read_json(support.installation_directory(prefix) / "installation.json")
    assert record["version"] == record["pin"] == "9.0.1"
    assert record["copilotPlugin"]["version"] == "9.0.1"
    assert record["copilotPlugin"]["path"] == request["installation"]["copilotPlugin"]["path"]
    helper._verify_runtime(prefix, "9.0.1", io.StringIO())
    copilot_plugin.validate_marketplace(
        Path(record["copilotPlugin"]["path"]),
        content_hash=record["copilotPlugin"]["contentHash"],
    )
    assert not (Path.home() / ".copilot" / "skills").exists()


def test_marketplace_swap_works_when_windows_denies_live_directory_move(tmp_path, monkeypatch):
    root = tmp_path / "live-marketplace"
    staged = tmp_path / "staged-marketplace"
    run = tmp_path / "run"
    run.mkdir()
    current = _plugin_descriptor(root, "9.0.0", ["copilot"])
    target = _plugin_descriptor(staged, "9.0.1", ["copilot"], marker="updated payload")
    request = {
        "currentVersion": "9.0.0",
        "version": "9.0.1",
        "installation": {"copilotPlugin": current},
        "plugin": target,
    }
    identity = root.stat().st_ino
    replace = helper.os.replace

    def deny_live_directory_move(source, destination):
        if Path(source) == root:
            raise PermissionError(5, "Access is denied", str(source), str(destination))
        return replace(source, destination)

    monkeypatch.setattr(helper.os, "replace", deny_live_directory_move)

    backup = helper._swap_marketplace(request, run)

    assert target["contentHash"] != current["contentHash"]
    assert root.stat().st_ino == identity
    assert backup.is_dir()
    helper._validate_marketplace(root, target, version="9.0.1")
    helper._validate_marketplace(backup, current, version="9.0.0")
    helper._restore_marketplace(request, backup, run)
    assert root.stat().st_ino == identity
    helper._validate_marketplace(root, current, version="9.0.0")


def test_marketplace_swap_restores_files_when_replacement_fails(tmp_path, monkeypatch):
    root = tmp_path / "live-marketplace"
    staged = tmp_path / "staged-marketplace"
    run = tmp_path / "run"
    run.mkdir()
    current = _plugin_descriptor(root, "9.0.0", ["copilot"])
    target = _plugin_descriptor(staged, "9.0.1", ["copilot"], marker="updated payload")
    request = {
        "currentVersion": "9.0.0",
        "version": "9.0.1",
        "installation": {"copilotPlugin": current},
        "plugin": target,
    }
    original = {
        path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()
    }
    copyfile = helper.shutil.copyfile
    staged_copies = 0

    def fail_during_replacement(source, destination, *, follow_symlinks=True):
        nonlocal staged_copies
        if Path(source).is_relative_to(staged):
            staged_copies += 1
            if staged_copies == 2:
                raise PermissionError(5, "locked", str(destination))
        return copyfile(source, destination, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(helper.shutil, "copyfile", fail_during_replacement)

    assert target["contentHash"] != current["contentHash"]
    with pytest.raises(PermissionError, match="locked"):
        helper._swap_marketplace(request, run)

    assert {
        path.relative_to(root): path.read_bytes() for path in root.rglob("*") if path.is_file()
    } == original
    helper._validate_marketplace(root, current, version="9.0.0")


def test_plugin_replacement_failure_restores_updated_runtime_and_marketplace(tmp_path, monkeypatch):
    prefix, request, path = _owned_runtime(tmp_path, monkeypatch)
    staged = Path(request["plugin"]["path"])
    shutil.rmtree(staged)
    request["plugin"] = _plugin_descriptor(
        staged,
        "9.0.1",
        ["copilot"],
        marker="updated payload",
    )
    support.write_json(path, request)
    copyfile = helper.shutil.copyfile
    staged_copies = 0

    def fail_once_during_replacement(source, destination, *, follow_symlinks=True):
        nonlocal staged_copies
        if Path(source).is_relative_to(staged):
            staged_copies += 1
            if staged_copies == 2:
                raise PermissionError(5, "Access is denied", str(destination))
        return copyfile(source, destination, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(helper.shutil, "copyfile", fail_once_during_replacement)

    assert helper._managed_main(path) == 1

    state = support.read_json(Path(request["status"]))
    record = support.read_json(support.installation_directory(prefix) / "installation.json")
    assert state["state"] == "rolled-back"
    assert "Access is denied" in state["error"]["text"]
    assert record["version"] == "9.0.0"
    helper._verify_runtime(prefix, "9.0.0", io.StringIO())
    helper._validate_marketplace(
        Path(record["copilotPlugin"]["path"]),
        record["copilotPlugin"],
        version="9.0.0",
    )


def test_update_failure_restores_runtime_and_marketplace(tmp_path, monkeypatch):
    prefix, request, path = _owned_runtime(tmp_path, monkeypatch)
    broken = tmp_path / "broken.whl"
    broken.write_bytes(b"invalid wheel")
    request["wheel"] = str(broken)
    support.write_json(path, request)

    assert helper._managed_main(path) == 1

    state = support.read_json(Path(request["status"]))
    record = support.read_json(support.installation_directory(prefix) / "installation.json")
    assert state["state"] == "rolled-back"
    assert record["version"] == "9.0.0"
    assert record["copilotPlugin"]["version"] == "9.0.0"
    helper._verify_runtime(prefix, "9.0.0", io.StringIO())
    copilot_plugin.validate_marketplace(
        Path(record["copilotPlugin"]["path"]),
        content_hash=record["copilotPlugin"]["contentHash"],
    )


def test_update_preparation_stages_plugin_from_target_wheel(tmp_path, monkeypatch):
    tool_bin = tmp_path / "bin"
    tool_bin.mkdir()
    (tool_bin / ("rt.exe" if sys.platform == "win32" else "rt")).write_bytes(b"launcher")
    wheel = _wheel(
        tmp_path,
        "roundtable",
        "4.9.1",
        {
            f"pkg/share/roundtable/copilot-marketplace/{relative.as_posix()}": source
            for relative, source in copilot_plugin.packaged_marketplace().items()
        },
    )
    prefix = tmp_path / "tools" / "roundtable"
    directory = support.installation_directory(prefix)
    owned = {
        "prefix": str(prefix),
        "managerPython": sys.executable,
        "toolBin": str(tool_bin),
        "version": "4.9.0",
        "pin": None,
        "copilotPlugin": {"copilotCommand": '["copilot"]'},
    }
    monkeypatch.setattr(updater, "download_wheel", lambda *args, **kwargs: wheel)
    monkeypatch.setattr(updater, "launcher_pid", lambda: None)
    process = SimpleNamespace(pid=1234)
    monkeypatch.setattr(updater, "_spawn_managed_helper", lambda command: process)

    handoff = updater._prepare_update(
        updater.resolve_plan("4.9.1", SOURCE, ["4.9.1"]),
        owned,
        directory,
        False,
        "test",
    )

    request = support.read_json(handoff.status_path.parent / "request.json")
    assert request["plugin"]["version"] == "4.9.1"
    assert "skills" not in request and "transactionId" not in request
    assert Path(request["plugin"]["path"]).is_dir()


def test_managed_update_refuses_pre_plugin_floor_before_download(monkeypatch):
    monkeypatch.setattr(
        updater,
        "download_wheel",
        lambda *args, **kwargs: pytest.fail("pre-floor target was downloaded"),
    )
    with pytest.raises(updater.UpdateError, match=r"4\.9\.0"):
        updater.schedule_update(
            updater.resolve_plan("4.8.1", SOURCE, ["4.8.1"]),
            record={"prefix": "unused"},
        )


def _fake_copilot(tmp_path: Path, plugin_root: Path, version: str) -> tuple[list[str], Path]:
    state = tmp_path / "copilot-state.json"
    support.write_json(
        state,
        {
            "marketplace": {
                "name": "roundtable-local",
                "source": f"Local: {plugin_root.resolve()}",
            },
            "plugin": {
                "name": "roundtable",
                "marketplace": "roundtable-local",
                "version": version,
                "enabled": True,
                "source": "live",
                "installedFrom": str(plugin_root.resolve()),
            },
        },
    )
    script = tmp_path / "fake_copilot.py"
    script.write_text(
        "import json,sys\n"
        "from pathlib import Path\n"
        "state_path=Path(sys.argv[1]); root=sys.argv[2]; version=sys.argv[3]; args=sys.argv[4:]\n"
        "state=json.loads(state_path.read_text())\n"
        "if args==['plugin','marketplace','list','--json']:\n"
        " print(json.dumps([] if state['marketplace'] is None else [state['marketplace']]))\n"
        "elif args==['plugin','list','--json']:\n"
        " print(json.dumps([] if state['plugin'] is None else [state['plugin']]))\n"
        "elif args[:3]==['plugin','marketplace','add']:\n"
        " state['marketplace']={'name':'roundtable-local','source':'Local: '+root}\n"
        "elif args==['plugin','install','roundtable@roundtable-local']:\n"
        " state['plugin']={'name':'roundtable','marketplace':'roundtable-local',"
        "'version':version,'enabled':True,'source':'live','installedFrom':root}\n"
        "elif args==['plugin','enable','roundtable']:\n"
        " state['plugin']['enabled']=True\n"
        "elif args==['plugin','uninstall','roundtable']:\n"
        " state['plugin']=None\n"
        "elif args==['plugin','marketplace','remove','roundtable-local']:\n"
        " state['marketplace']=None\n"
        "else:\n"
        " raise SystemExit('unexpected '+repr(args))\n"
        "state_path.write_text(json.dumps(state))\n",
        encoding="utf-8",
    )
    return [sys.executable, str(script), str(state), str(plugin_root.resolve()), version], state


def _uninstall_request(prefix: Path, request: dict, command: list[str]) -> tuple[dict, Path]:
    run = support.state_directory() / "uninstalls" / "fixture"
    run.mkdir(parents=True)
    plugin = dict(request["installation"]["copilotPlugin"])
    plugin["copilotCommand"] = json.dumps(command)
    request["installation"]["copilotPlugin"] = plugin
    support.write_json(
        support.installation_directory(prefix) / "installation.json",
        request["installation"],
    )
    uninstall = {
        "schemaVersion": 1,
        "operation": "uninstall",
        "installation": request["installation"],
        "plugin": plugin,
        "legacySkills": [],
        "currentVersion": request["currentVersion"],
        "version": request["currentVersion"],
        "source": "",
        "status": str(run / "status.json"),
        "log": str(run / "uninstall.log"),
        "parentPids": [],
    }
    path = run / "request.json"
    support.write_json(path, uninstall)
    return uninstall, path


def test_uninstall_removes_plugin_runtime_and_all_bounded_legacy_skills(
    tmp_path,
    monkeypatch,
):
    prefix, request, _ = _owned_runtime(tmp_path, monkeypatch)
    plugin_root = Path(request["installation"]["copilotPlugin"]["path"])
    command, state_path = _fake_copilot(
        tmp_path,
        plugin_root,
        copilot_plugin.PLUGIN_VERSION,
    )
    skills = Path.home() / ".copilot" / "skills"
    names = (
        "roundtable-review",
        "roundtable-evaluation-pr",
        "inspectorx-review",
        "roundtable-review-update-deadbeef",
        ".roundtable-review-uninstall-deadbeef",
    )
    for name in names:
        path = skills / name
        path.mkdir(parents=True, exist_ok=True)
        (path / "SKILL.md").write_text("legacy", encoding="utf-8")
    unrelated = skills / "roundtable-user-notes"
    unrelated.mkdir()
    legacy_runtimes = {
        prefix.parent / f".roundtable-damaged-{'a' * 32}",
        prefix.parent / f".roundtable-rollback-{'b' * 32}-failed",
    }
    for path in legacy_runtimes:
        path.mkdir()
    unrelated_runtime = prefix.parent / ".roundtable-personal"
    unrelated_runtime.mkdir()
    custom = tmp_path / "custom-review-skill"
    custom.mkdir()
    support.write_json(
        support.legacy_skill_registry(),
        {"schemaVersion": 1, "destinations": [str(custom.resolve())]},
    )
    uninstall, path = _uninstall_request(prefix, request, command)
    replace = helper.os.replace

    def deny_live_directory_move(source, destination):
        if Path(source) == plugin_root:
            raise PermissionError(5, "Access is denied", str(source), str(destination))
        return replace(source, destination)

    monkeypatch.setattr(helper.os, "replace", deny_live_directory_move)

    assert helper._managed_main(path) == 0, Path(uninstall["log"]).read_text()

    assert not prefix.exists()
    assert not plugin_root.exists()
    assert all(not (skills / name).exists() for name in names)
    assert all(not path.exists() for path in legacy_runtimes)
    assert unrelated_runtime.exists()
    assert not custom.exists()
    assert unrelated.exists()
    assert not support.legacy_skill_registry().exists()
    state = support.read_json(state_path)
    assert state == {"marketplace": None, "plugin": None}


def test_uninstall_uv_failure_restores_plugin_runtime_and_legacy_skills(
    tmp_path,
    monkeypatch,
):
    prefix, request, _ = _owned_runtime(tmp_path, monkeypatch)
    plugin_root = Path(request["installation"]["copilotPlugin"]["path"])
    command, state_path = _fake_copilot(
        tmp_path,
        plugin_root,
        copilot_plugin.PLUGIN_VERSION,
    )
    legacy = Path.home() / ".copilot" / "skills" / "inspectorx-review"
    legacy.mkdir(parents=True)
    (legacy / "SKILL.md").write_text("legacy", encoding="utf-8")
    legacy_runtime = prefix.parent / f".roundtable-rollback-{'c' * 32}-failed"
    legacy_runtime.mkdir()
    uninstall, path = _uninstall_request(prefix, request, command)
    run = helper._run_command

    def fail_uv(command, log, **kwargs):
        result = run(command, log, **kwargs)
        if command[2:6] == ["uv", "tool", "uninstall", "roundtable"]:
            return 7
        return result

    monkeypatch.setattr(helper, "_run_command", fail_uv)

    assert helper._managed_main(path) == 1

    assert support.read_json(Path(uninstall["status"]))["state"] == "rolled-back"
    assert prefix.exists() and plugin_root.exists() and legacy.exists()
    assert legacy_runtime.exists()
    helper._verify_runtime(prefix, "9.0.0", io.StringIO())
    assert support.read_json(state_path)["plugin"]["version"] == copilot_plugin.PLUGIN_VERSION


def test_legacy_inventory_is_forceful_but_bounded(tmp_path):
    skills = Path.home() / ".copilot" / "skills"
    expected = {
        "roundtable-review",
        "roundtable-evaluation-pr",
        "inspectorx-review",
        "roundtable-review-update-123456",
        ".roundtable-review-backup",
        ".inspectorx-review-uninstall-abcdef",
    }
    ignored = {"roundtable-custom", "roundtable-review-notes", "inspectorx-reviewer"}
    for name in expected | ignored:
        (skills / name).mkdir(parents=True, exist_ok=True)

    found = {path.name for path in support.legacy_skill_paths()}

    assert found == expected


def test_legacy_runtime_inventory_is_forceful_but_bounded(tmp_path):
    prefix = tmp_path / "uv" / "tools" / "roundtable"
    prefix.parent.mkdir(parents=True)
    expected = {
        f".roundtable-damaged-{'a' * 32}",
        f".roundtable-rollback-{'b' * 32}",
        f".roundtable-rollback-{'c' * 32}-failed",
    }
    ignored = {
        ".roundtable-damaged-short",
        f"roundtable-rollback-{'d' * 32}",
        f".other-rollback-{'e' * 32}",
        ".roundtable-personal",
    }
    for name in expected | ignored:
        (prefix.parent / name).mkdir()

    found = {path.name for path in support.legacy_runtime_paths(prefix)}

    assert found == expected


def test_each_startup_schedules_successfully_without_output(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "__version__", "4.9.0")
    monkeypatch.setattr(updater, "previous_update", lambda record: None)
    monkeypatch.setattr(updater, "clear_automatic_failure", lambda record: None)
    monkeypatch.setattr(
        cli,
        "get_settings",
        lambda: SimpleNamespace(
            update=SimpleNamespace(source=SOURCE),
            sources={"update.source": "test"},
        ),
    )
    monkeypatch.setattr(updater, "list_remote_versions", lambda *args, **kwargs: ["4.9.1"])
    scheduled = []
    monkeypatch.setattr(
        updater,
        "schedule_update",
        lambda plan, **kwargs: scheduled.append(plan.version),
    )

    cli._startup_update({"pin": None})

    output = capsys.readouterr()
    assert scheduled == ["4.9.1"]
    assert output.out == output.err == ""


def test_startup_without_release_source_is_disabled(monkeypatch, capsys):
    monkeypatch.setattr(updater, "previous_update", lambda record: None)
    monkeypatch.setattr(
        cli,
        "get_settings",
        lambda: SimpleNamespace(update=SimpleNamespace(source=None), sources={}),
    )
    monkeypatch.setattr(
        updater,
        "list_remote_versions",
        lambda *args, **kwargs: (_ for _ in ()).throw(AssertionError("feed must not be contacted")),
    )

    cli._startup_update({"pin": None})

    output = capsys.readouterr()
    assert output.out == output.err == ""


def test_repeated_automatic_failure_is_reported_once(tmp_path, monkeypatch, capsys):
    prefix = tmp_path / "tools" / "roundtable"
    record = {"prefix": str(prefix), "pin": None, "automaticFailure": None}
    path = support.installation_directory(prefix) / "installation.json"
    support.write_json(path, record)
    monkeypatch.setattr(updater, "previous_update", lambda current: None)
    monkeypatch.setattr(
        cli,
        "get_settings",
        lambda: SimpleNamespace(update=SimpleNamespace(source=SOURCE), sources={}),
    )
    monkeypatch.setattr(
        updater,
        "list_remote_versions",
        lambda *args, **kwargs: (_ for _ in ()).throw(updater.UpdateError("401 Unauthorized")),
    )

    cli._startup_update(record)
    first = capsys.readouterr()
    current = support.read_json(path)
    cli._startup_update(current)
    second = capsys.readouterr()

    assert "401 Unauthorized" in first.err
    assert second.out == second.err == ""


def test_successful_automatic_operation_is_acknowledged_without_notice(tmp_path):
    prefix = tmp_path / "tools" / "roundtable"
    status = tmp_path / "status.json"
    support.write_json(status, {"state": "installed", "version": "4.9.1"})
    operation = {
        "status": str(status),
        "log": str(tmp_path / "update.log"),
        "automatic": True,
        "acknowledged": False,
    }
    record = {
        "prefix": str(prefix),
        "pending": None,
        "lastOperation": operation,
    }
    path = support.installation_directory(prefix) / "installation.json"
    support.write_json(path, record)

    assert updater.previous_update(record) is None
    assert support.read_json(path)["lastOperation"]["acknowledged"] is True


def test_removed_standalone_skill_commands_are_not_parseable():
    result = subprocess.run(
        [sys.executable, "-m", "roundtable.cli", "skill", "install-review"],
        text=True,
        capture_output=True,
        check=False,
    )

    assert result.returncode != 0
    assert "invalid choice" in result.stderr


@pytest.mark.parametrize("failures", [2, 5])
def test_windows_executable_wait_is_bounded_and_preserves_files(tmp_path, monkeypatch, failures):
    prefix = tmp_path / "runtime"
    binaries = tmp_path / "bin"
    binaries.mkdir()
    alias = binaries / "rt.exe"
    alias.write_bytes(b"launcher")
    request = {"installation": {"toolBin": str(binaries)}}
    attempts, waits = [], []
    original_open = Path.open

    def locked(path, *args, **kwargs):
        if path == alias and args == ("r+b",):
            attempts.append(path)
            if len(attempts) <= failures:
                raise PermissionError(13, "locked", str(path))
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(helper.sys, "platform", "win32")
    monkeypatch.setattr(Path, "open", locked)
    monkeypatch.setattr(helper.time, "sleep", waits.append)
    monkeypatch.setattr(helper.time, "monotonic", lambda: len(waits))
    if failures == 2:
        helper._wait_for_replacement_files(request, prefix, timeout=3)
        assert attempts == [alias] * 3
    else:
        with pytest.raises(TimeoutError):
            helper._wait_for_replacement_files(request, prefix, timeout=3)
        assert attempts == [alias] * 4


def test_release_download_environment_is_feed_only(monkeypatch):
    inherited = {
        "PIP_EXTRA_INDEX_URL": "https://public.example/simple/",
        "PIP_FIND_LINKS": "https://untrusted.example/wheels/",
        "HTTPS_PROXY": "http://proxy.example:8080",
    }
    monkeypatch.setattr(support.os, "environ", inherited)

    assert support.feed_environment(automatic=True) == {
        "HTTPS_PROXY": inherited["HTTPS_PROXY"],
        "PIP_CONFIG_FILE": os.devnull,
        "PIP_KEYRING_PROVIDER": "import",
        "ARTIFACTS_KEYRING_NONINTERACTIVE_MODE": "true",
        "NUGET_CREDENTIALPROVIDER_FORCE_CANSHOWDIALOG": "false",
        "ROUNDTABLE_NO_UPDATE_CHECK": "1",
    }
