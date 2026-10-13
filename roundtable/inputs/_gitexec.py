"""Byte-safe git invocation helper shared by the inputs subsystem.

Runs ``git`` with arguments passed as a list (never a shell string) for injection
safety, and reads stdout as raw bytes decoded UTF-8 with no newline translation so
diff content is preserved byte-for-byte (Python's text mode would otherwise apply
universal-newline translation and could rewrite ``\\r\\n`` inside a diff body).
"""

from __future__ import annotations

import os
import subprocess
import tempfile
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

#: Maximum decoded git stdout (16 MiB, measured as UTF-8 bytes). subprocess has
#: no buffer cap; reject oversized output rather than capture an incomplete diff.
MAX_BUFFER = 16 * 1024 * 1024

# Git for Windows requires this opt-in before checkout/removal touches paths
# beyond the legacy Win32 MAX_PATH limit. It is harmless on other platforms.
LONG_PATHS_ARGS = ("-c", "core.longpaths=true")
GIT_POLICY_VERSION = 1
_AUTHORIZATION_ENV = "ROUNDTABLE_GIT_HTTP_AUTHORIZATION"


class GitProfile(StrEnum):
    """Operation-specific policy applied at the sole Git process boundary."""

    READ = "read"
    REMOTE_FETCH = "remote-fetch"
    LOCAL_IMPORT = "local-import"
    WORKTREE = "worktree"
    CONTEXT = "context"
    BUNDLE = "bundle"


_NETWORK_PROTOCOLS = "https:http:ssh:file"
_LOCAL_PROTOCOLS = "file"


def _empty_hooks_dir() -> str:
    path = Path(tempfile.gettempdir()) / "roundtable-git-hooks-v1"
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    return str(path)


def _profile_for(args: list[str]) -> GitProfile:
    known = {
        "apply",
        "bundle",
        "cat-file",
        "clone",
        "config",
        "diff",
        "fetch",
        "init",
        "log",
        "merge-base",
        "remote",
        "reset",
        "rev-parse",
        "show",
        "status",
        "update-ref",
        "worktree",
    }
    command = next((item for item in args if item in known), "")
    if command in {"clone", "fetch"}:
        return GitProfile.REMOTE_FETCH
    if command == "worktree" or command in {"init", "config", "update-ref"}:
        return GitProfile.WORKTREE
    if command in {"diff", "log", "show"}:
        return GitProfile.CONTEXT
    if command == "bundle":
        return GitProfile.BUNDLE
    return GitProfile.READ


def _redact(value: str) -> str:
    """Keep credentials out of diagnostics while retaining a useful location."""
    from urllib.parse import urlsplit, urlunsplit

    try:
        parsed = urlsplit(value)
    except ValueError:
        return value
    if parsed.scheme and parsed.netloc and ("@" in parsed.netloc or parsed.query):
        host = parsed.netloc.rsplit("@", 1)[-1]
        return urlunsplit((parsed.scheme, host, parsed.path, "", ""))
    return value


def _authorization_secrets(header: str | None) -> tuple[str, ...]:
    if not header:
        return ()
    _name, colon, header_value = header.partition(":")
    header_value = header_value.strip() if colon else header
    _scheme, separator, credential = header_value.partition(" ")
    return tuple(
        dict.fromkeys(
            value
            for value in (
                header,
                header_value if colon else "",
                credential if separator else "",
            )
            if value
        )
    )


def _redact_stderr(
    stderr: str,
    args: list[str],
    *,
    secrets: tuple[str, ...] = (),
) -> str:
    from urllib.parse import parse_qsl, unquote, urlsplit

    safe = stderr
    for arg in args:
        redacted = _redact(arg)
        if redacted != arg:
            safe = safe.replace(arg, redacted)
            try:
                parsed = urlsplit(arg)
                url_secrets = (
                    parsed.username,
                    parsed.password,
                    parsed.query,
                    *(value for _key, value in parse_qsl(parsed.query)),
                )
            except ValueError:
                url_secrets = ()
            for secret in url_secrets:
                if secret:
                    safe = safe.replace(secret, "***").replace(unquote(secret), "***")
    for secret in secrets:
        safe = safe.replace(secret, "***")
    return safe


def _redact_process_output(
    output: bytes | None,
    args: list[str],
    *,
    secrets: tuple[str, ...],
) -> bytes | None:
    """Redact captured output attached to a subprocess exception."""
    if output is None:
        return None
    return _redact_stderr(
        output.decode("utf-8", errors="replace"),
        args,
        secrets=secrets,
    ).encode("utf-8")


class GitError(RuntimeError):
    """Raised when a git command exits non-zero (and the caller requested check)."""

    def __init__(self, args: list[str], returncode: int, stderr: str) -> None:
        self.args_list = args
        self.returncode = returncode
        self.stderr = stderr
        safe_args = [_redact(arg) for arg in args]
        super().__init__(f"git {' '.join(safe_args)} failed (exit {returncode}): {stderr.strip()}")


class GitOutputLimitError(RuntimeError):
    """Raised instead of returning silently truncated git output."""


@dataclass(frozen=True)
class GitResult:
    stdout: str
    stderr: str
    returncode: int
    stdout_bytes: bytes = b""

    @property
    def ok(self) -> bool:
        return self.returncode == 0


def run_git(
    args: list[str],
    cwd: str,
    *,
    timeout: float | None = 30.0,
    check: bool = True,
    profile: GitProfile | None = None,
    input_data: bytes | None = None,
    http_extra_header: str | None = None,
) -> GitResult:
    """Run ``git <args>`` in ``cwd``. Returns a :class:`GitResult`.

    UTF-8 decode with ``errors='replace'`` and no newline translation — diff
    bytes are preserved.
    """
    selected = profile or _profile_for(args)
    if http_extra_header is not None:
        if selected != GitProfile.REMOTE_FETCH:
            raise ValueError("HTTP authorization is permitted only for remote Git operations")
        if not http_extra_header or "\r" in http_extra_header or "\n" in http_extra_header:
            raise ValueError("HTTP authorization must be one non-empty header")
    command_args = list(args)
    command = next(
        (item for item in command_args if item in {"diff", "log", "show"}),
        "",
    )
    if selected == GitProfile.CONTEXT and command == "diff":
        command_index = command_args.index("diff")
        command_args[command_index + 1 : command_index + 1] = ["--no-ext-diff", "--no-textconv"]
    common = [
        "--no-replace-objects",
        *LONG_PATHS_ARGS,
        "-c",
        f"core.hooksPath={_empty_hooks_dir()}",
        "-c",
        "core.fsmonitor=false",
        "-c",
        "credential.helper=",
        "-c",
        "gc.auto=0",
        "-c",
        "maintenance.auto=false",
    ]
    if http_extra_header is not None:
        common.append(f"--config-env=http.extraheader={_AUTHORIZATION_ENV}")
    env = os.environ.copy()
    env.pop(_AUTHORIZATION_ENV, None)
    env.update(
        {
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": "",
            "SSH_ASKPASS": "",
            "GCM_INTERACTIVE": "Never",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_ATTR_NOSYSTEM": "1",
            "LC_ALL": "C.UTF-8",
        }
    )
    if http_extra_header is not None:
        env[_AUTHORIZATION_ENV] = http_extra_header
    if selected == GitProfile.REMOTE_FETCH:
        env["GIT_ALLOW_PROTOCOL"] = _NETWORK_PROTOCOLS
    elif selected in {GitProfile.LOCAL_IMPORT, GitProfile.BUNDLE}:
        env["GIT_ALLOW_PROTOCOL"] = _LOCAL_PROTOCOLS
    else:
        env["GIT_ALLOW_PROTOCOL"] = ""
    authorization_secrets = _authorization_secrets(http_extra_header)
    try:
        proc = subprocess.run(
            ["git", *common, *command_args],
            cwd=cwd,
            capture_output=True,
            timeout=timeout,
            input=input_data,
            env=env,
        )
    except subprocess.TimeoutExpired as err:
        # TimeoutExpired retains captured stdout/stderr. Git must not be able to
        # smuggle the authorization value into an exception through either field.
        err.output = _redact_process_output(
            err.output,
            args,
            secrets=authorization_secrets,
        )
        err.stderr = _redact_process_output(
            err.stderr,
            args,
            secrets=authorization_secrets,
        )
        raise
    raw_stdout = proc.stdout.decode("utf-8", errors="replace")
    output_bytes = len(raw_stdout.encode("utf-8"))
    if output_bytes > MAX_BUFFER:
        raise GitOutputLimitError(
            f"git {' '.join(_redact(arg) for arg in args)} decoded stdout exceeds the "
            f"{MAX_BUFFER}-byte "
            f"capture limit ({output_bytes} bytes)"
        )
    stdout = _redact_stderr(raw_stdout, args, secrets=authorization_secrets)
    stderr = _redact_stderr(
        proc.stderr.decode("utf-8", errors="replace"),
        args,
        secrets=authorization_secrets,
    )
    result = GitResult(
        stdout=stdout,
        stderr=stderr,
        returncode=proc.returncode,
        stdout_bytes=(stdout.encode("utf-8") if authorization_secrets else proc.stdout),
    )
    if check and not result.ok:
        raise GitError(args, proc.returncode, stderr)
    return result
