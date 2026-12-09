"""Unit tests for the SDK optional-dependency guard + version surface."""

from __future__ import annotations

import inspect
import sys
import tomllib
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from roundtable.backend.sdk.compat import (
    PINNED_SDK_VERSION,
    SDK_DISTRIBUTION,
    VERIFIED_CLI_VERSION,
    VERIFIED_SDK_PROTOCOL,
    SdkUnavailableError,
    SdkVersions,
    require_sdk,
    require_terminal_tool_support,
    resolve_copilot_runtime,
    sdk_versions,
)


def _fake_copilot(version: str, protocol: str) -> ModuleType:
    mod = ModuleType("copilot")
    mod.__version__ = version  # type: ignore[attr-defined]
    mod._sdk_protocol_version = protocol  # type: ignore[attr-defined]
    return mod


def test_manifest_matches_the_adapter_sdk_pin() -> None:
    manifest = Path(__file__).resolve().parents[3] / "pyproject.toml"
    dependencies = tomllib.loads(manifest.read_text(encoding="utf-8"))["project"]["dependencies"]
    assert f"{SDK_DISTRIBUTION}=={PINNED_SDK_VERSION}" in dependencies


def test_require_sdk_missing_raises_with_hint(monkeypatch: pytest.MonkeyPatch) -> None:
    # `None` in sys.modules makes `import copilot` raise ImportError.
    monkeypatch.setitem(sys.modules, "copilot", None)
    with pytest.raises(SdkUnavailableError) as exc:
        require_sdk()
    assert "scripts/bootstrap.py" in str(exc.value)


def test_resolve_runtime_checks_and_connects_to_explicit_binary(monkeypatch, tmp_path):
    from roundtable.backend.sdk import compat

    executable = tmp_path / "copilot"
    executable.touch()
    monkeypatch.setattr(
        compat.shutil, "which", lambda *_args, **_kwargs: pytest.fail("override must win")
    )

    def version(command, **_kwargs):
        assert command == [str(executable.resolve()), "--no-auto-update", "--version"]
        return SimpleNamespace(stdout=f"GitHub Copilot CLI {VERIFIED_CLI_VERSION}.\n")

    monkeypatch.setattr(compat.subprocess, "run", version)
    runtime = resolve_copilot_runtime({"COPILOT_CLI_PATH": str(executable)})
    connection = runtime.connection(
        require_sdk(),
        working_directory=str(tmp_path),
        base_directory=str(tmp_path),
        env={"COPILOT_OFFLINE": "true"},
    )
    assert connection.path == str(executable.resolve())
    assert connection.working_directory == str(tmp_path)
    assert connection.base_directory == str(tmp_path)
    assert connection.env == {"COPILOT_OFFLINE": "true"}
    assert runtime.version == VERIFIED_CLI_VERSION


def test_resolve_runtime_stops_before_cli_lookup_on_sdk_drift(monkeypatch):
    from roundtable.backend.sdk import compat

    monkeypatch.setitem(sys.modules, "copilot", _fake_copilot("1.0.9", "3"))
    monkeypatch.setattr(
        compat.shutil, "which", lambda *_args, **_kwargs: pytest.fail("must reject drift first")
    )
    with pytest.raises(SdkUnavailableError, match=r"Detected Copilot SDK 1\.0\.9"):
        resolve_copilot_runtime({})


def test_require_sdk_returns_module(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _fake_copilot(PINNED_SDK_VERSION, VERIFIED_SDK_PROTOCOL)
    monkeypatch.setitem(sys.modules, "copilot", fake)
    assert require_sdk() is fake


def test_terminal_tool_support_is_required_at_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(
        sys.modules, "copilot", _fake_copilot(PINNED_SDK_VERSION, VERIFIED_SDK_PROTOCOL)
    )
    with pytest.raises(SdkUnavailableError, match="terminal custom-tool support"):
        require_terminal_tool_support()


def test_sdk_versions_reads_module_attrs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(
        sys.modules, "copilot", _fake_copilot(PINNED_SDK_VERSION, VERIFIED_SDK_PROTOCOL)
    )
    versions = sdk_versions()
    assert versions == SdkVersions(package=PINNED_SDK_VERSION, protocol=VERIFIED_SDK_PROTOCOL)
    assert versions.matches_pin is True


def test_sdk_versions_flags_pin_drift(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "copilot", _fake_copilot("1.0.9", "2024-11"))
    assert sdk_versions().matches_pin is False


def test_sdk_versions_tolerates_missing_attrs(monkeypatch: pytest.MonkeyPatch) -> None:
    bare = ModuleType("copilot")
    monkeypatch.setitem(sys.modules, "copilot", bare)
    versions = sdk_versions()
    assert versions == SdkVersions(package="unknown", protocol="unknown")


def test_sdk_versions_reads_protocol_module_shape(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = _fake_copilot(PINNED_SDK_VERSION, "unused")
    protocol = ModuleType("copilot._sdk_protocol_version")
    protocol.SDK_PROTOCOL_VERSION = int(VERIFIED_SDK_PROTOCOL)  # type: ignore[attr-defined]
    fake._sdk_protocol_version = protocol  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "copilot", fake)

    assert sdk_versions().protocol == VERIFIED_SDK_PROTOCOL


def test_pinned_sdk_exposes_session_usage_billing_contract() -> None:
    from copilot.session import CopilotSession
    from copilot.session_events import UsageGetMetricsResult

    session = CopilotSession("contract-test", SimpleNamespace())
    signature = inspect.signature(session.rpc.usage.get_metrics)
    assert "timeout" in signature.parameters
    assert {"total_nano_aiu", "total_premium_request_cost"} <= set(
        UsageGetMetricsResult.__dataclass_fields__
    )
