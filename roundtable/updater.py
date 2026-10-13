"""Feed discovery and coordinated user-tool updates/removal on Windows and POSIX.

Authenticated pip acquires release wheels; uv owns environment replacement.
An external stdlib helper waits for runtime/launcher exit and active invocations,
then verifies installation or restores the previous runtime. Installation policy,
plugin ownership and bounded diagnostics live outside the replaced environment.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import site
import subprocess
import sys
import uuid
import zipfile
from collections.abc import Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from email.parser import BytesParser
from importlib.metadata import Distribution, PackageNotFoundError
from pathlib import Path

from ._update_support import (
    SCHEMA_VERSION,
    FileLock,
    command_text,
    feed_environment,
    installation_directory,
    noninteractive_environment,
    process_running,
    read_json,
    retained_output,
    sanitize,
    state_directory,
    write_json,
)

PACKAGE_NAME = "roundtable"
LATEST = "latest"
MIN_MANAGED_VERSION = "4.9.0"

# A published feed version is strictly ``MAJOR.MINOR.PATCH`` (PEP 440, no ``v``); a
# *requested* version may add a leading ``v`` for convenience and is normalised
# back to the canonical bare form.
_VERSION_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_REQUESTED_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
# The line `pip index versions` prints, e.g. `Available versions: 1.2.0, 1.1.0`.
_AVAILABLE_RE = re.compile(r"^\s*Available versions:\s*(?P<list>.+)$", re.MULTILINE)


class UpdateError(Exception):
    """A self-update could not proceed (bad version, no releases, pip failure)."""


def parse_version(version: str) -> tuple[int, int, int] | None:
    """Return the sortable ``(major, minor, patch)`` of an ``X.Y.Z`` string, else None."""
    match = _VERSION_RE.match(version.strip())
    if match is None:
        return None
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


def normalize_version(requested: str) -> str:
    """Canonicalise a user-supplied version to bare ``X.Y.Z`` (accepts a leading ``v``)."""
    match = _REQUESTED_RE.match(requested.strip())
    if match is None:
        raise UpdateError(
            f"invalid version {requested!r}: expected 'X.Y.Z' (e.g. 1.0.0) or 'latest'"
        )
    return "{}.{}.{}".format(*match.groups())


def require_managed_version(version: str) -> None:
    target = parse_version(version)
    floor = parse_version(MIN_MANAGED_VERSION)
    if target is None or floor is None or target < floor:
        raise UpdateError(
            f"managed updates require Roundtable {MIN_MANAGED_VERSION} or newer; "
            "use the current checkout bootstrap to migrate"
        )


def parse_available_versions(pip_index_output: str) -> list[str]:
    """Extract the ``X.Y.Z`` versions from ``pip index versions`` stdout."""
    match = _AVAILABLE_RE.search(pip_index_output)
    if match is None:
        return []
    return [
        candidate
        for raw in match.group("list").split(",")
        if parse_version(candidate := raw.strip()) is not None
    ]


def sort_versions_desc(versions: Sequence[str]) -> list[str]:
    """Return the unique valid ``X.Y.Z`` versions, newest first."""
    valid = {version for version in versions if parse_version(version) is not None}
    return sorted(valid, key=lambda version: parse_version(version), reverse=True)  # type: ignore[arg-type]


def is_outdated(current: str, available: Sequence[str]) -> str | None:
    """Return the newest available version iff it is strictly newer than ``current``.

    Returns ``None`` when up to date, when nothing is published, or when ``current``
    is not a clean ``X.Y.Z`` (a ``+dev`` editable/source build) — such a build has
    no meaningful place in the release order, so it is never reported as outdated.
    """
    current_parsed = parse_version(current)
    if current_parsed is None:
        return None
    ordered = sort_versions_desc(available)
    if not ordered:
        return None
    latest = ordered[0]
    return latest if parse_version(latest) > current_parsed else None  # type: ignore[operator]


def select_version(requested: str | None, available: Sequence[str]) -> str:
    """Pick the target version from ``available`` (newest-first) for ``requested``.

    ``None``/``latest`` picks the highest version; an explicit version must exist
    as a published feed version. Raises :class:`UpdateError` with an actionable
    message otherwise.
    """
    ordered = sort_versions_desc(available)
    if requested is None or requested.strip().lower() == LATEST:
        if not ordered:
            raise UpdateError(
                "no released versions found on the feed yet. A release publishes on "
                "merge to main once _version.py + CHANGELOG.md are bumped."
            )
        return ordered[0]
    target = normalize_version(requested)
    if target not in ordered:
        available_note = ", ".join(ordered) if ordered else "(none published)"
        raise UpdateError(
            f"version {target} is not published to the feed. Available: {available_note}"
        )
    return target


def is_editable(direct_url_json: str | None) -> bool:
    """Pure test of a dist's ``direct_url.json`` for a modern editable ('-e') install."""
    if not direct_url_json:
        return False
    try:
        data = json.loads(direct_url_json)
    except (ValueError, TypeError):
        return False
    return bool(isinstance(data, dict) and data.get("dir_info", {}).get("editable"))


def is_under_any(path: Path, roots: Sequence[str]) -> bool:
    """Pure: is ``path`` inside any of ``roots`` (a site-packages-style directory)?"""
    resolved = Path(path).resolve()
    for root in roots:
        try:
            resolved.relative_to(Path(root).resolve())
            return True
        except ValueError:
            continue
    return False


def _site_roots() -> list[str]:
    roots = list(site.getsitepackages()) if hasattr(site, "getsitepackages") else []
    user = site.getusersitepackages()
    if user:
        roots.append(user)
    return roots


def current_install_is_editable() -> bool:
    """True when the running ``roundtable`` is an editable/source install.

    Such an install *is* a working tree, so reinstalling from the feed would
    clobber local work — the CLI refuses and points the user at git instead. Also
    the honesty seam for provenance: when this is true, :mod:`roundtable`
    suffixes the version with ``+dev`` so unreleased code never stamps a clean
    release label. Detected via the PEP 610 ``direct_url.json`` marker (modern
    ``pip install -e``) OR the package importing from outside site-packages (legacy
    editable / source checkout, which record no marker). A missing installed dist
    also counts.
    """
    try:
        dist = Distribution.from_name(PACKAGE_NAME)
    except PackageNotFoundError:
        return True
    if is_editable(dist.read_text("direct_url.json")):
        return True
    return not is_under_any(Path(__file__).resolve().parent, _site_roots())


def runtime_argv() -> list[str]:
    """Bind installed runtimes without allowing the caller's checkout to shadow them."""
    flags = [] if current_install_is_editable() else ["-I"]
    return [str(Path(sys.executable).absolute()), *flags, "-m", "roundtable.cli"]


@dataclass(frozen=True)
class UpdatePlan:
    """A fully resolved, ready-to-run update (no side effects performed yet)."""

    version: str
    source: str
    is_latest: bool


def resolve_plan(
    requested: str | None,
    source: str,
    available: Sequence[str],
) -> UpdatePlan:
    """Resolve ``requested`` against ``available`` into a runnable :class:`UpdatePlan`."""
    version = select_version(requested, available)
    is_latest = requested is None or requested.strip().lower() == LATEST
    return UpdatePlan(
        version=version,
        source=source,
        is_latest=is_latest,
    )


# ── Windows launcher replacement (pure decision + helper argv) ───────────────
def find_launcher_pid(
    processes: dict[int, tuple[int, str]],
    start_pid: int,
    *,
    launcher_stem: str = PACKAGE_NAME,
    max_depth: int = 16,
) -> int | None:
    """Pure: the pid of the ``roundtable.exe`` console-script launcher ancestor, or None.

    ``processes`` maps ``pid -> (parent_pid, image_basename)`` (a process snapshot).
    Walks the parent chain up from ``start_pid`` looking for a process whose image
    starts with ``launcher_stem`` (e.g. ``roundtable.exe``) — that process holds
    the live launcher ``.exe`` open, so pip must wait for *it* to exit. The launcher
    is usually a *grand*parent (a venv ``python.exe`` redirector sits between it and
    the CLI), so the immediate parent alone is insufficient. A ``python -m
    roundtable`` run has no such ancestor ⇒ None ⇒ the synchronous path. Cycle-
    and depth-guarded.
    """
    stem = launcher_stem.lower()
    pid = start_pid
    seen: set[int] = set()
    for _ in range(max_depth):
        entry = processes.get(pid)
        if entry is None or pid in seen:
            return None
        seen.add(pid)
        parent_pid, image = entry
        names = {stem, f"{stem}.exe"}
        if stem == PACKAGE_NAME:
            names.update({"rt", "rt.exe"})
        if image.strip().lower() in names:
            return pid
        pid = parent_pid
    return None


# ── I/O seams for the detached launcher-safe update ──────────────────────────
def _snapshot_processes() -> dict[int, tuple[int, str]]:
    """Windows-only: snapshot all processes as ``pid -> (parent_pid, image_basename)``.

    Uses Toolhelp to inspect the complete parent chain. An inspection failure
    is not evidence that no launcher holds the installed executable.
    """
    if sys.platform != "win32":
        return {}
    import ctypes
    from ctypes import wintypes

    class _ProcessEntry(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_size_t),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", ctypes.c_char * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    kernel32.Process32First.argtypes = (wintypes.HANDLE, ctypes.POINTER(_ProcessEntry))
    kernel32.Process32Next.argtypes = (wintypes.HANDLE, ctypes.POINTER(_ProcessEntry))
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    snapshot = kernel32.CreateToolhelp32Snapshot(0x2, 0)  # TH32CS_SNAPPROCESS
    if snapshot in (0, ctypes.c_void_p(-1).value, None):
        raise ctypes.WinError(ctypes.get_last_error())
    processes: dict[int, tuple[int, str]] = {}
    try:
        entry = _ProcessEntry()
        entry.dwSize = ctypes.sizeof(_ProcessEntry)
        ok = kernel32.Process32First(snapshot, ctypes.byref(entry))
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())
        while ok:
            processes[int(entry.th32ProcessID)] = (
                int(entry.th32ParentProcessID),
                entry.szExeFile.decode(errors="replace"),
            )
            ok = kernel32.Process32Next(snapshot, ctypes.byref(entry))
    finally:
        kernel32.CloseHandle(snapshot)
    return processes


def launcher_pid() -> int | None:
    """The pid of the live ``roundtable.exe`` launcher ancestor, or None.

    None ⇒ not launched via the Windows console-script exe (``python -m`` or any
    non-Windows install) ⇒ pip can upgrade in-place synchronously. A pid ⇒ the caller
    managed helper must wait for this pid to exit before replacing the uv tool.
    """
    if sys.platform != "win32":
        return None
    return find_launcher_pid(_snapshot_processes(), os.getpid())


@dataclass(frozen=True)
class DetachedUpdate:
    """Where a launched background update writes its progress and final result."""

    log_path: Path
    status_path: Path


def _update_state_dir() -> Path:
    """The base dir for throwaway updater workspaces, *outside* the install tree.

    ``%LOCALAPPDATA%\\Roundtable\\updater`` on Windows, else ``~/.roundtable/updater``.
    Out-of-tree matters: the helper must not run from files pip is rewriting.
    """
    return state_directory()


def _deploy_update_helper(run_dir: Path) -> Path:
    """Copy the stdlib-only helper into ``run_dir`` and return its path.

    Copied (not referenced in place) so it survives the package being reinstalled and
    executes from outside the install tree. Uses a plain byte copy — no ``shutil`` —
    to keep the dependency surface trivial.
    """
    source = Path(__file__).with_name("_update_helper.py")
    dest = run_dir / "update_helper.py"
    dest.write_bytes(source.read_bytes())
    support = Path(__file__).with_name("_update_support.py")
    (run_dir / "_update_support.py").write_bytes(support.read_bytes())
    return dest


# ── I/O seams (the two functions the CLI calls; monkeypatched in tests) ──────
def list_remote_versions(source: str, *, automatic: bool = False) -> list[str]:
    """Return the feed's published ``X.Y.Z`` versions via ``pip index versions``.

    Shelling to pip for discovery means the call shares pip's keyring/artifacts-keyring
    auth — so it succeeds in exactly the environments where the subsequent install would.
    """
    try:
        proc = subprocess.run(
            [
                sys.executable,
                "-m",
                "pip",
                "index",
                "versions",
                PACKAGE_NAME,
                "--index-url",
                source,
            ],
            capture_output=True,
            text=True,
            timeout=30,
            stdin=subprocess.DEVNULL if automatic else None,
            env=feed_environment(automatic=automatic),
        )
    except (OSError, subprocess.SubprocessError) as err:
        raise UpdateError(f"could not run bounded pip discovery: {sanitize(str(err))}") from err
    if proc.returncode != 0:
        combined = f"{proc.stdout}\n{proc.stderr}".lower()
        # The package simply isn't published yet (empty feed / unknown name) — that
        # is an empty result, not a failure, so `--list` and `latest` can report
        # "no versions" cleanly. A real auth/network error carries a different
        # signal (401/403/connection…) and must still surface loudly.
        failures = (
            "401",
            "403",
            "unauthorized",
            "forbidden",
            "connection",
            "certificate",
            "proxyerror",
            "retrying",
            "timed out",
            "keyring",
            "credential",
        )
        if "no matching distribution" in combined and not any(
            term in combined for term in failures
        ):
            return []
        raise UpdateError(
            f"pip index versions failed for {source} (exit {proc.returncode}). "
            f"Check the feed URL and your credentials (artifacts-keyring / PAT).\n"
            f"{retained_output(proc.stdout + proc.stderr)['text']}"
        )
    return parse_available_versions(proc.stdout)


def download_wheel(
    source: str,
    version: str,
    destination: Path,
    *,
    automatic: bool = False,
    python: str | None = None,
) -> Path:
    """Acquire exactly the requested distribution, never a public-name fallback."""
    from .settings import validate_update_source

    validate_update_source(source)
    target = normalize_version(version)
    destination.mkdir(parents=True, exist_ok=True)
    command = [
        python or sys.executable,
        "-m",
        "pip",
        "download",
        "--no-deps",
        "--only-binary=:all:",
        "--dest",
        str(destination),
        "--index-url",
        source,
        f"{PACKAGE_NAME}=={target}",
    ]
    result = _captured(command, automatic=automatic, timeout=300)
    if result.returncode:
        raise UpdateError(
            f"download failed (exit {result.returncode}): {command_text(command)}\n"
            f"{retained_output(result.stdout + result.stderr)['text']}"
        )
    wheels = list(destination.glob("*.whl"))
    if len(wheels) != 1:
        raise UpdateError(f"expected exactly one Roundtable wheel in {destination}")
    _validate_wheel(wheels[0], target)
    return wheels[0]


def _validate_wheel(wheel: Path, version: str) -> None:
    try:
        with zipfile.ZipFile(wheel) as archive:
            metadata = [name for name in archive.namelist() if name.endswith(".dist-info/METADATA")]
            if len(metadata) != 1 or archive.getinfo(metadata[0]).file_size > 65536:
                raise UpdateError(f"invalid distribution metadata in {wheel}")
            fields = BytesParser().parsebytes(archive.read(metadata[0]))
            if fields.get("Name", "").lower() != PACKAGE_NAME or fields.get("Version") != version:
                raise UpdateError(f"wheel identity does not match {PACKAGE_NAME}=={version}")
    except (OSError, zipfile.BadZipFile) as err:
        raise UpdateError(f"cannot validate downloaded wheel: {sanitize(str(err))}") from err


def _captured(command: list[str], *, automatic: bool = False, timeout: float = 30):
    try:
        return subprocess.run(
            command,
            capture_output=True,
            text=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL if automatic else None,
            env=feed_environment(automatic=automatic),
        )
    except (OSError, subprocess.SubprocessError) as err:
        raise UpdateError(f"{command_text(command)}: {sanitize(str(err))}") from err


def diagnostic_failure(stage: str, error: str, *, source: str = "", version: str = "") -> Path:
    path = _update_state_dir() / "failures" / f"{uuid.uuid4().hex}.json"
    write_json(
        path,
        {
            "schemaVersion": SCHEMA_VERSION,
            "state": "failed",
            "stage": stage,
            "source": sanitize(source),
            "version": version,
            "error": retained_output(error),
        },
    )
    return path


def register_managed_installation(
    manager_python: str,
    tool_bin: str,
    dependency_index: str | None = None,
    copilot_plugin: dict | None = None,
    *,
    lock_held: bool = False,
) -> dict:
    """Record verified uv ownership separately from legacy source-only settings."""
    prefix = Path(sys.prefix).resolve()
    manager = Path(manager_python).resolve()
    binaries = Path(tool_bin).resolve()
    if current_install_is_editable() or not (prefix / "uv-receipt.toml").is_file():
        raise UpdateError(f"not an owned uv tool environment: {prefix}")
    if is_under_any(manager, [str(prefix)]) or is_under_any(binaries, [str(prefix)]):
        raise UpdateError(
            "updater interpreter and tool bin must be outside the replaced environment"
        )
    if not manager.is_file() or not binaries.is_dir():
        raise UpdateError("updater interpreter or tool executable directory is missing")
    if dependency_index:
        from .settings import validate_update_source

        validate_update_source(dependency_index, source_name="dependency index")
    if not isinstance(copilot_plugin, dict):
        raise UpdateError("managed installation requires verified Copilot plugin ownership")
    required_plugin = {
        "marketplace",
        "plugin",
        "path",
        "version",
        "contentHash",
        "copilotCommand",
        "registeredPath",
    }
    if set(copilot_plugin) != required_plugin or not all(
        isinstance(copilot_plugin.get(name), str) and copilot_plugin[name]
        for name in required_plugin
    ):
        raise UpdateError("verified Copilot plugin ownership is invalid")
    installed_version = Distribution.from_name(PACKAGE_NAME).version
    require_managed_version(installed_version)
    if (
        copilot_plugin["marketplace"] != "roundtable-local"
        or copilot_plugin["plugin"] != PACKAGE_NAME
        or copilot_plugin["version"] != installed_version
        or Path(copilot_plugin["path"]).resolve()
        != Path(copilot_plugin["registeredPath"]).resolve()
    ):
        raise UpdateError("verified Copilot plugin ownership does not match Roundtable")
    result = _captured([str(manager), "-m", "uv", "--version"])
    if result.returncode:
        raise UpdateError(
            f"uv unavailable for managed updates: {retained_output(result.stderr)['text']}"
        )
    path = installation_directory(prefix) / "installation.json"
    if lock_held:
        return _write_managed_installation(
            path,
            prefix=prefix,
            manager=manager,
            binaries=binaries,
            dependency_index=dependency_index,
            copilot_plugin=copilot_plugin,
            installed_version=installed_version,
        )
    with FileLock(path.parent / "lock"):
        return _write_managed_installation(
            path,
            prefix=prefix,
            manager=manager,
            binaries=binaries,
            dependency_index=dependency_index,
            copilot_plugin=copilot_plugin,
            installed_version=installed_version,
        )


def _write_managed_installation(
    path: Path,
    *,
    prefix: Path,
    manager: Path,
    binaries: Path,
    dependency_index: str | None,
    copilot_plugin: dict,
    installed_version: str,
) -> dict:
    previous = read_json(path) or {}
    pending = previous.get("pending")
    if pending:
        status = read_json(Path(pending["status"])) or {}
        if process_running(int(pending["helperPid"])) or status.get("state") not in {
            "installed",
            "failed",
            "rolled-back",
        }:
            raise UpdateError(f"cannot register over a pending operation: {pending['status']}")
    record = {
        "schemaVersion": SCHEMA_VERSION,
        "prefix": str(prefix),
        "managerPython": str(manager),
        "toolBin": str(binaries),
        "dependencyIndex": dependency_index,
        "version": installed_version,
        "pin": previous.get("pin"),
        "pinSource": previous.get("pinSource"),
        "copilotPlugin": copilot_plugin,
        "pending": None,
        "lastOperation": previous.get("lastOperation"),
        "automaticFailure": previous.get("automaticFailure"),
    }
    write_json(path, record)
    return record


def managed_installation() -> dict | None:
    if current_install_is_editable():
        return None
    prefix = Path(sys.prefix).resolve()
    if not (prefix / "uv-receipt.toml").is_file():
        return None
    record = read_json(installation_directory(prefix) / "installation.json")
    if record is not None:
        if record.get("schemaVersion") != SCHEMA_VERSION or record.get("prefix") != str(prefix):
            raise UpdateError("managed-installation state is incompatible; rerun bootstrap")
        if not isinstance(record.get("copilotPlugin"), dict):
            raise UpdateError(
                "this installation predates the Roundtable Copilot plugin; "
                "rerun the current checkout bootstrap to migrate"
            )
        require_managed_version(str(record.get("version", "")))
        return record
    raise UpdateError(
        "legacy uv installation needs checkout-bootstrap registration and plugin migration"
    )


@contextmanager
def managed_invocation():
    """Register operational users before a helper can replace their environment."""
    record = managed_installation()
    if record is None:
        yield None
        return
    directory = installation_directory(Path(record["prefix"]))
    lease = directory / "active" / f"{os.getpid()}-{uuid.uuid4().hex}.json"
    with FileLock(directory / "lock"):
        record = read_json(directory / "installation.json")
        if record is None or not Path(record["prefix"]).is_dir():
            raise UpdateError("managed installation was removed while waiting for its lock")
        _require_usable_state(record)
        write_json(lease, {"pid": os.getpid()})
    try:
        yield record
    finally:
        lease.unlink(missing_ok=True)


def _require_usable_state(record: dict) -> None:
    actual = Distribution.from_name(PACKAGE_NAME).version
    if record.get("version") != actual:
        path = installation_directory(Path(record["prefix"])) / "installation.json"
        raise UpdateError(
            f"runtime changed outside a verified update (recorded {record.get('version')}, "
            f"installed {actual}); inspect {path} and rerun checkout bootstrap to repair it"
        )
    plugin = record.get("copilotPlugin")
    if not isinstance(plugin, dict) or plugin.get("version") != actual:
        raise UpdateError(
            "managed Copilot plugin ownership is missing or does not match the runtime; "
            "rerun bootstrap"
        )
    pending = record.get("pending")
    if not isinstance(pending, dict):
        return
    if pending.get("operation") == "uninstall":
        status = read_json(Path(pending["status"])) or {}
        if status.get("state") not in {"failed", "rolled-back"} or process_running(
            int(pending["helperPid"])
        ):
            raise UpdateError(
                f"uninstall pending; finish or repair it before reuse: {pending['status']}"
            )
    status = read_json(Path(pending["status"])) or {}
    if status.get("state") in {
        "damaged",
        "replacing",
        "verifying-runtime",
        "replacing-plugin",
        "refreshing-skills",
    }:
        raise UpdateError(f"installation is not verified usable; inspect {pending['status']}")


def previous_update(record: dict) -> dict | None:
    operation = record.get("pending") or record.get("lastOperation")
    if not isinstance(operation, dict) or operation.get("acknowledged"):
        return None
    status = read_json(Path(operation["status"]))
    if status is None or status.get("state") not in {
        "installed",
        "failed",
        "rolled-back",
        "damaged",
        "uninstalled",
        "uninstalled-with-leftovers",
    }:
        return None
    _acknowledge_operation(record, operation)
    if operation.get("automatic") and status.get("state") == "installed":
        return None
    return status


def _acknowledge_operation(record: dict, operation: dict) -> None:
    path = installation_directory(Path(record["prefix"])) / "installation.json"
    with FileLock(path.parent / "lock"):
        current = read_json(path)
        if current is None:
            return
        for name in ("pending", "lastOperation"):
            candidate = current.get(name)
            if isinstance(candidate, dict) and candidate.get("status") == operation.get("status"):
                candidate["acknowledged"] = True
                write_json(path, current)
                operation["acknowledged"] = True
                return


def record_automatic_failure(
    record: dict,
    *,
    stage: str,
    error: str,
    source: str,
) -> bool:
    fingerprint = hashlib.sha256(
        sanitize(f"{stage}\n{source}\n{error}").encode("utf-8")
    ).hexdigest()
    path = installation_directory(Path(record["prefix"])) / "installation.json"
    with FileLock(path.parent / "lock"):
        current = read_json(path) or record
        previous = current.get("automaticFailure")
        if isinstance(previous, dict) and previous.get("fingerprint") == fingerprint:
            return False
        current["automaticFailure"] = {
            "fingerprint": fingerprint,
            "stage": stage,
        }
        write_json(path, current)
    return True


def clear_automatic_failure(record: dict) -> None:
    if not record.get("automaticFailure"):
        return
    path = installation_directory(Path(record["prefix"])) / "installation.json"
    with FileLock(path.parent / "lock"):
        current = read_json(path) or record
        if current.pop("automaticFailure", None) is not None:
            write_json(path, current)


def local_update_record() -> dict | None:
    """Read display-only policy without enrolling or modifying an installation."""
    if current_install_is_editable():
        return None
    return read_json(installation_directory(Path(sys.prefix)) / "installation.json")


def schedule_update(
    plan: UpdatePlan, *, automatic: bool = False, source_layer: str = "", record: dict | None = None
) -> DetachedUpdate:
    """Prepare a verified artifact and schedule one recoverable managed replacement."""
    require_managed_version(plan.version)
    owned = record or managed_installation()
    if owned is None:
        raise UpdateError(
            "automatic replacement requires a managed user installation; rerun bootstrap"
        )
    directory = installation_directory(Path(owned["prefix"]))
    with FileLock(directory / "lock"):
        owned = read_json(directory / "installation.json") or owned
        _require_usable_state(owned)
        pending = owned.get("pending")
        if isinstance(pending, dict) and process_running(int(pending.get("helperPid", 0))):
            return DetachedUpdate(Path(pending["log"]), Path(pending["status"]))
        return _prepare_update(plan, owned, directory, automatic, source_layer)


def uninstall_plan() -> dict:
    """Inspect registered ownership without enrolling or mutating a source checkout."""
    from . import copilot_plugin
    from ._update_helper import _validate_installation
    from ._update_support import legacy_runtime_paths, legacy_skill_paths

    owned = local_update_record()
    if owned is None:
        raise UpdateError("uninstall requires a registered user tool; install with bootstrap first")
    if owned.get("schemaVersion") != SCHEMA_VERSION or owned.get("prefix") != str(
        Path(sys.prefix).resolve()
    ):
        raise UpdateError("uninstall record does not match the running managed installation")
    _require_usable_state(owned)
    pending = owned.get("pending")
    if pending:
        status = read_json(Path(pending["status"])) or {}
        if status.get("state") not in {"failed", "rolled-back", "installed"} or process_running(
            int(pending["helperPid"])
        ):
            raise UpdateError(f"finish the pending update before uninstall: {pending['status']}")
    _validate_installation({"installation": owned, "operation": "uninstall"})
    plugin = owned.get("copilotPlugin")
    if not isinstance(plugin, dict):
        raise UpdateError("uninstall requires checkout bootstrap for a legacy installation")
    copilot_plugin.validate_marketplace(
        Path(plugin["path"]),
        content_hash=plugin["contentHash"],
    )
    command = json.loads(plugin["copilotCommand"])
    copilot_plugin.verify_registration(
        Path(plugin["path"]),
        command=command,
    )
    return {
        "installation": owned,
        "plugin": plugin,
        "legacySkills": [str(path) for path in legacy_skill_paths()],
        "legacyRuntimes": [str(path) for path in legacy_runtime_paths(Path(owned["prefix"]))],
    }


def schedule_uninstall() -> DetachedUpdate:
    """Run removal outside the installed runtime after active invocations exit."""
    plan = uninstall_plan()
    owned = plan["installation"]
    directory = installation_directory(Path(owned["prefix"]))
    with FileLock(directory / "lock"):
        current = read_json(directory / "installation.json")
        if current != owned:
            raise UpdateError("installation changed during uninstall preparation; retry")
        run = state_directory() / "uninstalls" / uuid.uuid4().hex
        run.mkdir(parents=True, mode=0o700)
        request = {
            "schemaVersion": SCHEMA_VERSION,
            "operation": "uninstall",
            "installation": owned,
            "plugin": plan["plugin"],
            "legacySkills": plan["legacySkills"],
            "legacyRuntimes": plan["legacyRuntimes"],
            "currentVersion": owned["version"],
            "version": owned["version"],
            "source": "",
            "status": str(run / "status.json"),
            "log": str(run / "uninstall.log"),
            "parentPids": [os.getpid()],
            "transactionId": uuid.uuid4().hex,
        }
        pid = launcher_pid()
        if pid is not None:
            request["parentPids"].append(pid)
        helper = _deploy_update_helper(run)
        path = run / "request.json"
        write_json(path, request)
        write_json(Path(request["status"]), {"state": "scheduled", "operation": "uninstall"})
        owned["pending"] = {
            "operation": "uninstall",
            "status": request["status"],
            "log": request["log"],
            "request": str(path),
            "helperPid": os.getpid(),
        }
        write_json(directory / "installation.json", owned)
        try:
            process = _spawn_managed_helper(
                [owned["managerPython"], "-B", str(helper), "--request", str(path)]
            )
        except (OSError, RuntimeError) as err:
            owned["pending"] = None
            write_json(directory / "installation.json", owned)
            write_json(
                Path(request["status"]),
                {"state": "failed", "operation": "uninstall", "error": retained_output(str(err))},
            )
            raise UpdateError(
                f"cannot schedule uninstall; diagnostics: {request['status']}"
            ) from err
        owned["pending"]["helperPid"] = process.pid
        write_json(directory / "installation.json", owned)
        return DetachedUpdate(Path(request["log"]), Path(request["status"]))


def _prepare_update(
    plan: UpdatePlan,
    owned: dict,
    directory: Path,
    automatic: bool,
    source_layer: str,
) -> DetachedUpdate:
    from .copilot_plugin import stage_wheel_marketplace

    run_dir = directory / "runs" / uuid.uuid4().hex
    run_dir.mkdir(parents=True, mode=0o700)
    status_path, log_path = run_dir / "status.json", run_dir / "update.log"
    request = {
        "schemaVersion": SCHEMA_VERSION,
        "state": "preparing",
        "source": plan.source,
        "sourceLayer": source_layer,
        "currentVersion": owned["version"],
        "version": plan.version,
        "installation": owned,
        "automatic": automatic,
        "desiredPin": owned.get("pin") if automatic else (None if plan.is_latest else plan.version),
        "status": str(status_path),
        "log": str(log_path),
        "parentPids": [os.getpid()],
    }
    try:
        wheel = download_wheel(plan.source, plan.version, run_dir / "wheels", automatic=automatic)
        staged = run_dir / "staged-marketplace"
        request["plugin"] = stage_wheel_marketplace(
            wheel,
            staged,
            version=plan.version,
        )
        pid = launcher_pid()
        if pid is not None:
            request["parentPids"].append(pid)
        request["wheel"] = str(wheel)
        helper = _deploy_update_helper(run_dir)
        request_path = run_dir / "request.json"
        request["requestPath"] = str(request_path)
        write_json(request_path, request)
        write_json(status_path, {**request, "state": "scheduled"})
        process = _spawn_managed_helper(
            [owned["managerPython"], str(helper), "--request", str(request_path)]
        )
        owned["pending"] = {
            "status": str(status_path),
            "log": str(log_path),
            "helperPid": process.pid,
            "request": str(request_path),
            "automatic": automatic,
        }
        write_json(directory / "installation.json", owned)
        return DetachedUpdate(log_path, status_path)
    except (OSError, RuntimeError, ValueError, UpdateError) as err:
        write_json(
            status_path,
            {
                "state": "failed",
                "stage": "preparation",
                "version": plan.version,
                "source": plan.source,
                "error": retained_output(str(err)),
            },
        )
        raise UpdateError(f"{sanitize(str(err))}\nDiagnostics: {status_path}") from err


def _spawn_managed_helper(command: list[str]):
    return subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=None if sys.stderr.isatty() else subprocess.DEVNULL,
        close_fds=True,
        env=noninteractive_environment(),
        start_new_session=sys.platform != "win32",
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        if sys.platform == "win32"
        else 0,
    )
