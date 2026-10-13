"""Dependency-free state and coordination shared with the out-of-tree updater."""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

SCHEMA_VERSION = 1
OUTPUT_LIMIT = 8000
LEGACY_SKILL_NAMES = (
    "roundtable-review",
    "roundtable-evaluation-pr",
    "inspectorx-review",
)
_URL = re.compile(r"https?://[^\s<>\"']+")
_SECRET = re.compile(
    r"(?i)((?:authorization|password|passwd|token|secret|device[_ -]?code)\s*[:=]\s*)"
    r"(?:bearer\s+)?[^\s,;]+"
)
_LEGACY_RUNTIME = re.compile(r"\.roundtable-(?:damaged|rollback)-[0-9a-f]{32}(?:-failed)?")


def state_directory() -> Path:
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        return base / "Roundtable" / "updater"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "Roundtable" / "updater"
    base = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state")
    return base / "roundtable" / "updater"


def installation_directory(prefix: Path) -> Path:
    identity = os.path.normcase(str(prefix.resolve()))
    key = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:24]
    return state_directory() / "installations" / key


def registered_skills(path: Path) -> list[str]:
    data = read_json(path)
    if data is None:
        return []
    destinations = data.get("destinations")
    if data.get("schemaVersion") != SCHEMA_VERSION or not isinstance(destinations, list):
        raise ValueError(f"invalid review-skill registry: {path}")
    if not all(isinstance(item, str) and Path(item).is_absolute() for item in destinations):
        raise ValueError(f"invalid destinations in {path}")
    return destinations


def legacy_skill_registry() -> Path:
    return state_directory() / "review-skills.json"


def legacy_skill_paths(*, home: Path | None = None) -> list[Path]:
    user_home = (home or Path.home()).resolve()
    skills_root = user_home / ".copilot" / "skills"
    candidates: set[Path] = set()
    if skills_root.is_dir():
        for skill in LEGACY_SKILL_NAMES:
            candidates.update((skills_root / skill, skills_root / f".{skill}-backup"))
            for operation in ("install", "update", "uninstall"):
                candidates.update(skills_root.glob(f"{skill}-{operation}-*"))
                candidates.update(skills_root.glob(f".{skill}-{operation}-*"))
            candidates.update(
                path
                for path in skills_root.glob(f".{skill}-*")
                if re.fullmatch(rf"\.{re.escape(skill)}-[a-z0-9_]{{8}}", path.name)
            )
    registry = legacy_skill_registry()
    for value in registered_skills(registry):
        candidates.add(
            _safe_registry_skill_path(
                Path(value),
                user_home=user_home,
                skills_root=skills_root,
            )
        )
    return sorted(
        (path for path in candidates if path.exists() or path.is_symlink()),
        key=lambda path: os.path.normcase(str(path)),
    )


def legacy_runtime_paths(prefix: Path) -> list[Path]:
    resolved = prefix.resolve()
    if resolved.name.casefold() != "roundtable" or len(resolved.parts) < 3:
        raise ValueError(f"refusing legacy runtime inventory for {prefix}")
    root = resolved.parent
    if not root.is_dir():
        return []
    return sorted(
        (
            path
            for path in root.iterdir()
            if _LEGACY_RUNTIME.fullmatch(path.name) and (path.exists() or path.is_symlink())
        ),
        key=lambda path: os.path.normcase(str(path)),
    )


def _safe_registry_skill_path(
    path: Path,
    *,
    user_home: Path,
    skills_root: Path,
) -> Path:
    if not path.is_absolute():
        raise ValueError(f"legacy skill path must be absolute: {path}")
    resolved = path.resolve()
    protected = {
        Path(resolved.anchor),
        user_home,
        Path.cwd().resolve(),
        state_directory().resolve(),
        skills_root.resolve(),
    }
    if len(resolved.parts) < 3 or any(
        resolved == item or resolved in item.parents for item in protected
    ):
        raise ValueError(f"refusing broad legacy skill path: {path}")
    return path


def read_json(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        data = json.loads(_read_state_text(path))
    except (OSError, ValueError) as err:
        raise RuntimeError(f"cannot read updater state {path}: {sanitize(str(err))}") from err
    if not isinstance(data, dict):
        raise RuntimeError(f"updater state must be an object: {path}")
    return data


def _read_state_text(path: Path) -> str:
    for attempt in range(20):
        try:
            return path.read_text(encoding="utf-8")
        except PermissionError:
            if sys.platform != "win32" or attempt == 19:
                raise
            time.sleep(0.05)
    raise AssertionError("unreachable state-read retry")


def _replace_state_file(temporary: Path, path: Path) -> None:
    for attempt in range(20):
        try:
            os.replace(temporary, path)
            return
        except PermissionError:
            if sys.platform != "win32" or attempt == 19:
                raise
            time.sleep(0.05)


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    temporary = path.with_name(f".{path.name}-{os.getpid()}.tmp")
    try:
        with temporary.open("w", encoding="utf-8") as handle:
            if os.name != "nt":
                os.chmod(temporary, 0o600)
            json.dump(data, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        _replace_state_file(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _safe_url(match: re.Match[str]) -> str:
    parsed = urlsplit(match.group())
    host = parsed.netloc.rsplit("@", 1)[-1]
    return urlunsplit((parsed.scheme, host, parsed.path, "[REDACTED]" if parsed.query else "", ""))


def sanitize(text: str) -> str:
    sanitized = _URL.sub(_safe_url, text)
    sanitized = _SECRET.sub(r"\1[REDACTED]", sanitized)
    for key, value in os.environ.items():
        if len(value) >= 6 and any(
            word in key.upper() for word in ("TOKEN", "PAT", "PASSWORD", "SECRET")
        ):
            sanitized = sanitized.replace(value, "[REDACTED]")
    return sanitized


def retained_output(text: str) -> dict[str, Any]:
    clean = sanitize(text)
    return {
        "text": clean[:OUTPUT_LIMIT],
        "redacted": clean != text,
        "truncated": len(clean) > OUTPUT_LIMIT,
        "omittedCharacters": max(0, len(clean) - OUTPUT_LIMIT),
    }


def command_text(command: list[str]) -> str:
    rendered = subprocess.list2cmdline(command) if os.name == "nt" else shlex.join(command)
    return sanitize(rendered)


def noninteractive_environment() -> dict[str, str]:
    environment = dict(os.environ)
    environment["PIP_KEYRING_PROVIDER"] = "import"
    environment["ARTIFACTS_KEYRING_NONINTERACTIVE_MODE"] = "true"
    environment["NUGET_CREDENTIALPROVIDER_FORCE_CANSHOWDIALOG"] = "false"
    environment["ROUNDTABLE_NO_UPDATE_CHECK"] = "1"
    return environment


def feed_environment(*, automatic: bool = False) -> dict[str, str]:
    """Use the chosen release index without inherited extra-index resolution."""
    environment = noninteractive_environment() if automatic else dict(os.environ)
    environment["PIP_CONFIG_FILE"] = os.devnull
    environment.pop("PIP_EXTRA_INDEX_URL", None)
    environment.pop("PIP_FIND_LINKS", None)
    return environment


def process_running(pid: int) -> bool:
    if pid <= 0:
        raise RuntimeError(f"invalid updater process identity: {pid}")
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError as err:
            raise RuntimeError(f"cannot determine whether process {pid} exited: {err}") from err
        return True
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.GetExitCodeProcess.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        error = ctypes.get_last_error()
        if error == 87:
            return False
        raise OSError(error, f"cannot inspect updater process {pid}")
    try:
        code = wintypes.DWORD()
        if not kernel.GetExitCodeProcess(handle, ctypes.byref(code)):
            raise ctypes.WinError(ctypes.get_last_error())
        return code.value == 259
    finally:
        kernel.CloseHandle(handle)


class FileLock:
    """An OS-held installation lock; process exit releases it without stealing."""

    def __init__(self, path: Path, *, timeout: float = 30) -> None:
        self.path = path
        self.timeout = timeout
        self.handle: Any = None

    def acquire(self) -> FileLock:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.handle = self.path.open("a+b")
        self.handle.seek(0, os.SEEK_END)
        if self.handle.tell() == 0:
            self.handle.write(b"\0")
            self.handle.flush()
        deadline = time.monotonic() + self.timeout
        while True:
            try:
                self._lock()
                return self
            except OSError as err:
                if err.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    self.handle.close()
                    self.handle = None
                    raise
                if time.monotonic() >= deadline:
                    self.handle.close()
                    self.handle = None
                    raise TimeoutError(f"another update holds {self.path}") from err
                time.sleep(0.1)

    def _lock(self) -> None:
        self.handle.seek(0)
        if os.name == "nt":
            import msvcrt

            msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def release(self) -> None:
        if self.handle is None:
            return
        try:
            self.handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
        finally:
            self.handle.close()
            self.handle = None

    def __enter__(self) -> FileLock:
        return self.acquire()

    def __exit__(self, *exc: object) -> None:
        self.release()
