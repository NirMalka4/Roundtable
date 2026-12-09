from __future__ import annotations

import json
import subprocess
import zipfile
from pathlib import Path

import pytest

from roundtable import copilot_plugin


def _fake_copilot(monkeypatch, marketplace_root: Path):
    state: dict[str, object] = {"marketplace": None, "plugin": None}

    def run(command, **kwargs):
        command = list(command)
        arguments = command[1:]
        if arguments == ["plugin", "marketplace", "list", "--json"]:
            rows = [] if state["marketplace"] is None else [state["marketplace"]]
        elif arguments == ["plugin", "list", "--json"]:
            rows = [] if state["plugin"] is None else [state["plugin"]]
        elif arguments[:3] == ["plugin", "marketplace", "add"]:
            state["marketplace"] = {
                "name": copilot_plugin.MARKETPLACE_NAME,
                "source": f"Local: {marketplace_root.resolve()}",
            }
            return subprocess.CompletedProcess(command, 0, "", "")
        elif arguments == [
            "plugin",
            "install",
            f"{copilot_plugin.PLUGIN_NAME}@{copilot_plugin.MARKETPLACE_NAME}",
        ]:
            state["plugin"] = {
                "name": copilot_plugin.PLUGIN_NAME,
                "marketplace": copilot_plugin.MARKETPLACE_NAME,
                "version": copilot_plugin.PLUGIN_VERSION,
                "enabled": True,
                "source": "live",
                "installedFrom": str(marketplace_root.resolve()),
            }
            return subprocess.CompletedProcess(command, 0, "", "")
        elif arguments == ["plugin", "enable", copilot_plugin.PLUGIN_NAME]:
            state["plugin"]["enabled"] = True
            return subprocess.CompletedProcess(command, 0, "", "")
        elif arguments == ["plugin", "disable", copilot_plugin.PLUGIN_NAME]:
            state["plugin"]["enabled"] = False
            return subprocess.CompletedProcess(command, 0, "", "")
        elif arguments == ["plugin", "uninstall", copilot_plugin.PLUGIN_NAME]:
            state["plugin"] = None
            return subprocess.CompletedProcess(command, 0, "", "")
        elif arguments == [
            "plugin",
            "marketplace",
            "remove",
            copilot_plugin.MARKETPLACE_NAME,
        ]:
            state["marketplace"] = None
            return subprocess.CompletedProcess(command, 0, "", "")
        else:
            pytest.fail(f"unexpected Copilot command: {command}")
        return subprocess.CompletedProcess(command, 0, json.dumps(rows), "")

    monkeypatch.setattr(copilot_plugin.subprocess, "run", run)
    return state


def test_packaged_marketplace_contains_two_live_skills(tmp_path: Path) -> None:
    destination = tmp_path / "marketplace"

    result = copilot_plugin.stage_packaged_marketplace(
        destination,
        version="4.9.0",
    )

    assert result == {
        **copilot_plugin.validate_marketplace(destination),
        "version": "4.9.0",
    }
    assert result["plugin"] == "roundtable"
    assert result["marketplace"] == "roundtable-local"
    plugin = json.loads(
        (destination / "plugins" / "roundtable" / "plugin.json").read_text(encoding="utf-8")
    )
    assert plugin == {
        "$schema": copilot_plugin.PLUGIN_SCHEMA,
        "description": "Roundtable code-review and evaluation workflows",
        "name": "roundtable",
        "skills": "skills/",
        "version": copilot_plugin.PLUGIN_VERSION,
    }
    skills = destination / "plugins" / "roundtable" / "skills"
    assert sorted(path.name for path in skills.iterdir()) == sorted(copilot_plugin.SKILL_NAMES)
    for name in copilot_plugin.SKILL_NAMES:
        text = (skills / name / "SKILL.md").read_text(encoding="utf-8")
        assert f"name: {name}" in text


def test_staged_skills_are_authored_verbatim(tmp_path: Path) -> None:
    destination = tmp_path / "marketplace"

    copilot_plugin.stage_packaged_marketplace(
        destination,
        version="4.9.0",
    )

    for relative, source in copilot_plugin.packaged_marketplace().items():
        assert (destination / relative).read_text(encoding="utf-8") == source


def test_marketplace_validation_rejects_tampering(tmp_path: Path) -> None:
    destination = tmp_path / "marketplace"
    descriptor = copilot_plugin.stage_packaged_marketplace(
        destination,
        version="4.9.0",
    )
    skill = destination / "plugins" / "roundtable" / "skills" / "roundtable-review" / "SKILL.md"
    skill.write_text(skill.read_text(encoding="utf-8") + "\nchanged\n", encoding="utf-8")

    with pytest.raises(RuntimeError, match="content hash"):
        copilot_plugin.validate_marketplace(
            destination,
            content_hash=descriptor["contentHash"],
        )


def test_wheel_reader_requires_exact_authored_plugin_tree(tmp_path: Path) -> None:
    wheel = tmp_path / "roundtable-4.9.0-py3-none-any.whl"
    files = copilot_plugin.packaged_marketplace()
    with zipfile.ZipFile(wheel, "w") as archive:
        for relative, source in files.items():
            archive.writestr(
                f"roundtable-4.9.0.data/data/share/roundtable/"
                f"copilot-marketplace/{relative.as_posix()}",
                source,
            )

    assert copilot_plugin.wheel_marketplace(wheel) == files

    with zipfile.ZipFile(wheel, "a") as archive:
        archive.writestr(
            "duplicate/share/roundtable/copilot-marketplace/"
            "plugins/roundtable/skills/roundtable-review/SKILL.md",
            files[copilot_plugin.SKILL_FILES["roundtable-review"]],
        )
    with pytest.raises(RuntimeError, match="exactly one complete"):
        copilot_plugin.wheel_marketplace(wheel)


def test_stage_refuses_existing_destination(tmp_path: Path) -> None:
    destination = tmp_path / "marketplace"
    destination.mkdir()
    with pytest.raises(RuntimeError, match="already exists"):
        copilot_plugin.stage_marketplace(
            copilot_plugin.packaged_marketplace(),
            destination,
            version="4.9.0",
        )


def test_register_and_unregister_live_plugin(tmp_path: Path, monkeypatch) -> None:
    marketplace_root = tmp_path / "marketplace"
    copilot_plugin.stage_packaged_marketplace(
        marketplace_root,
        version="4.9.0",
    )
    state: dict[str, object] = {"marketplace": None, "plugin": None}
    calls: list[list[str]] = []

    def run(command, **kwargs):
        command = list(command)
        calls.append(command)
        arguments = command[1:]
        if arguments == ["plugin", "marketplace", "list", "--json"]:
            rows = [] if state["marketplace"] is None else [state["marketplace"]]
        elif arguments == ["plugin", "list", "--json"]:
            rows = [] if state["plugin"] is None else [state["plugin"]]
        elif arguments[:3] == ["plugin", "marketplace", "add"]:
            state["marketplace"] = {
                "name": copilot_plugin.MARKETPLACE_NAME,
                "source": f"Local: {marketplace_root.resolve()}",
            }
            return subprocess.CompletedProcess(command, 0, "", "")
        elif arguments == [
            "plugin",
            "install",
            f"{copilot_plugin.PLUGIN_NAME}@{copilot_plugin.MARKETPLACE_NAME}",
        ]:
            state["plugin"] = {
                "name": copilot_plugin.PLUGIN_NAME,
                "marketplace": copilot_plugin.MARKETPLACE_NAME,
                "version": copilot_plugin.PLUGIN_VERSION,
                "enabled": True,
                "source": "live",
                "installedFrom": str(marketplace_root.resolve()),
            }
            return subprocess.CompletedProcess(command, 0, "", "")
        elif arguments == ["plugin", "uninstall", copilot_plugin.PLUGIN_NAME]:
            state["plugin"] = None
            return subprocess.CompletedProcess(command, 0, "", "")
        elif arguments == [
            "plugin",
            "marketplace",
            "remove",
            copilot_plugin.MARKETPLACE_NAME,
        ]:
            state["marketplace"] = None
            return subprocess.CompletedProcess(command, 0, "", "")
        else:
            pytest.fail(f"unexpected Copilot command: {command}")
        return subprocess.CompletedProcess(command, 0, json.dumps(rows), "")

    monkeypatch.setattr(copilot_plugin.subprocess, "run", run)

    registered = copilot_plugin.register_plugin(
        marketplace_root,
        command=["copilot"],
    )
    assert registered["registeredPath"] == str(marketplace_root.resolve())
    assert state["plugin"] is not None

    copilot_plugin.unregister_plugin(marketplace_root, command=["copilot"])
    assert state == {"marketplace": None, "plugin": None}
    assert ["copilot", "plugin", "uninstall", "roundtable"] in calls
    assert [
        "copilot",
        "plugin",
        "marketplace",
        "remove",
        "roundtable-local",
    ] in calls


def test_install_plugin_registers_stable_marketplace(tmp_path: Path, monkeypatch) -> None:
    marketplace_root = tmp_path / "state" / "copilot-marketplace"
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "state"))
    monkeypatch.setattr(
        copilot_plugin,
        "stable_marketplace_path",
        lambda: marketplace_root,
    )
    state = _fake_copilot(monkeypatch, marketplace_root)

    result = copilot_plugin.install_plugin(
        version="4.9.0",
        command=["copilot"],
    )

    assert result["version"] == "4.9.0"
    assert marketplace_root.is_dir()
    assert state["plugin"] is not None
    skill_path = copilot_plugin.SKILL_FILES["roundtable-review"]
    assert (marketplace_root / skill_path).read_text(encoding="utf-8") == (
        Path(__file__).resolve().parents[3] / skill_path
    ).read_text(encoding="utf-8")


def test_install_plugin_rolls_back_marketplace_when_registration_fails(
    tmp_path: Path,
    monkeypatch,
) -> None:
    marketplace_root = tmp_path / "state" / "copilot-marketplace"
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "state"))
    monkeypatch.setattr(
        copilot_plugin,
        "stable_marketplace_path",
        lambda: marketplace_root,
    )
    state = _fake_copilot(monkeypatch, marketplace_root)
    monkeypatch.setattr(
        copilot_plugin,
        "verify_registration",
        lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("registration failed")),
    )

    with pytest.raises(RuntimeError, match="registration failed"):
        copilot_plugin.install_plugin(
            version="4.9.0",
            command=["copilot"],
        )

    assert not marketplace_root.exists()
    assert state == {"marketplace": None, "plugin": None}


def test_registration_refuses_same_name_from_another_marketplace(
    tmp_path: Path, monkeypatch
) -> None:
    marketplace_root = tmp_path / "marketplace"
    copilot_plugin.stage_packaged_marketplace(
        marketplace_root,
        version="4.9.0",
    )

    def run(command, **kwargs):
        arguments = list(command)[1:]
        rows = (
            []
            if arguments == ["plugin", "marketplace", "list", "--json"]
            else [
                {
                    "name": "roundtable",
                    "marketplace": "other",
                    "version": copilot_plugin.PLUGIN_VERSION,
                    "enabled": True,
                    "source": "live",
                }
            ]
        )
        return subprocess.CompletedProcess(command, 0, json.dumps(rows), "")

    monkeypatch.setattr(copilot_plugin.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="another source"):
        copilot_plugin.register_plugin(
            marketplace_root,
            command=["copilot"],
        )
