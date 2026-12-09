"""Import guard + version surface for the SDK backend.

The ``microsoft-copilot-sdk`` (imported as ``copilot``) is the LLM backend's core
dependency. Two concerns live here so no other module hard-imports ``copilot``:

* :func:`require_sdk` — lazy-import with a single, actionable error if the package
  is missing (a broken/incomplete install), keeping ``copilot`` out of the
  import path of offline commands such as ``--help`` and ``view``.
* :func:`sdk_versions` — surface the installed package + wire-protocol versions
  for diagnostics and the ``doctor`` check.

The SDK speaks a *version-checked* JSON-RPC protocol to the local ``copilot`` CLI;
the real handshake happens inside ``CopilotClient.start()`` (which raises on a
mismatch — classified as :attr:`errors.BackendOutcome.PROTOCOL_MISMATCH`). This
module checks the installed pair without opening a session.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any

# Pinned EXACT in pyproject (core dependency) — the wire protocol is version-locked
# to the CLI, so a drifting install is a real hazard, not a nuisance. Kept here as
# the single source for the runtime belt-and-suspenders check below.
SDK_DISTRIBUTION = "microsoft-copilot-sdk"
PINNED_SDK_VERSION = "2.0.10"
VERIFIED_SDK_PROTOCOL = "4"
VERIFIED_CLI_VERSION = "1.0.123"

_INSTALL_HINT = (
    f"The {SDK_DISTRIBUTION!r} package (the LLM backend) is not importable — this "
    "indicates a broken or incomplete install. Rerun scripts/bootstrap.py from "
    "the Roundtable checkout."
)


class SdkUnavailableError(ImportError):
    """The Copilot SDK is missing or incompatible."""


@dataclass(frozen=True)
class CopilotRuntime:
    path: str
    version: str
    sdk: SdkVersions

    def connection(
        self,
        sdk: ModuleType,
        *,
        env: dict[str, str] | None = None,
        working_directory: str | None = None,
        base_directory: str | None = None,
    ) -> Any:
        return sdk.RuntimeConnection.for_spawned_stdio(
            path=self.path,
            env=env,
            working_directory=working_directory,
            base_directory=base_directory,
        )

    def mismatch_hint(self) -> str:
        return (
            f"Detected Copilot CLI {self.version} at {self.path!r}, "
            f"SDK {self.sdk.package} (protocol {self.sdk.protocol}). "
            f"Use Copilot CLI {VERIFIED_CLI_VERSION} with SDK {PINNED_SDK_VERSION}, "
            "or set COPILOT_CLI_PATH to that compatible executable."
        )


@dataclass(frozen=True)
class SdkVersions:
    """Installed SDK package version and its declared wire-protocol version."""

    package: str
    protocol: str

    @property
    def matches_pin(self) -> bool:
        return self.package == PINNED_SDK_VERSION


def require_sdk() -> ModuleType:
    """Import and return the ``copilot`` module, or raise a clear install error.

    Kept as the *only* place that imports ``copilot``, so offline commands
    such as ``--help`` and ``view`` never pay the import cost.
    """
    try:
        import copilot
    except ImportError as exc:
        raise SdkUnavailableError(_INSTALL_HINT) from exc
    return copilot


def sdk_versions() -> SdkVersions:
    """Return the installed SDK package + wire-protocol versions (raises if absent)."""
    copilot = require_sdk()
    package = str(getattr(copilot, "__version__", "unknown"))
    protocol_value = getattr(copilot, "_sdk_protocol_version", "unknown")
    if isinstance(protocol_value, ModuleType):
        getter = getattr(protocol_value, "get_sdk_protocol_version", None)
        protocol_value = (
            getter()
            if callable(getter)
            else getattr(protocol_value, "SDK_PROTOCOL_VERSION", "unknown")
        )
    protocol = str(protocol_value)
    return SdkVersions(package=package, protocol=protocol)


def resolve_copilot_runtime(env: Mapping[str, str] | None = None) -> CopilotRuntime:
    """Check the exact executable that will be used for the SDK handshake."""
    versions = sdk_versions()
    if not versions.matches_pin or versions.protocol != VERIFIED_SDK_PROTOCOL:
        raise SdkUnavailableError(
            f"Detected Copilot SDK {versions.package} (protocol {versions.protocol}); "
            f"Roundtable requires SDK {PINNED_SDK_VERSION} (protocol {VERIFIED_SDK_PROTOCOL}). "
            "Rerun scripts/bootstrap.py from the Roundtable checkout."
        )
    lookup = os.environ if env is None else env
    override = lookup.get("COPILOT_CLI_PATH")
    candidate = override or shutil.which("copilot", path=lookup.get("PATH", os.defpath))
    if not candidate or not Path(candidate).is_file():
        raise RuntimeError(
            "GitHub Copilot CLI not found. Install Copilot CLI "
            f"{VERIFIED_CLI_VERSION} or set COPILOT_CLI_PATH to a compatible executable."
        )
    path = str(Path(candidate).resolve())
    command = ["node", path] if path.endswith(".js") else [path]
    try:
        result = subprocess.run(
            [*command, "--no-auto-update", "--version"],
            env=env,
            capture_output=True,
            encoding="utf-8",
            timeout=30,
            check=True,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError(f"Could not determine Copilot CLI version at {path!r}.") from exc
    match = re.search(r"\bCopilot CLI (\d+\.\d+\.\d+(?:-[\w.]+)?)", result.stdout)
    if match is None:
        raise RuntimeError(f"Could not determine Copilot CLI version at {path!r}.")
    return CopilotRuntime(path, match.group(1), versions)


def require_terminal_tool_support() -> ModuleType:
    """Fail startup unless the pinned SDK exposes the terminal-tool contract."""

    copilot = require_sdk()
    tool = getattr(copilot, "Tool", None)
    annotations = getattr(tool, "__annotations__", {})
    if tool is None or "parameters" not in annotations or "is_terminal" not in annotations:
        raise SdkUnavailableError(
            f"The installed {SDK_DISTRIBUTION} lacks terminal custom-tool support "
            f"required by Roundtable; install version {PINNED_SDK_VERSION}."
        )
    return copilot
