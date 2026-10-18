"""One credential resolution path for REST and ephemeral HTTPS Git."""

from __future__ import annotations

import base64
import os
import subprocess

from roundtable.providers import RemoteGitAuthorization

from .identity import parse_repository


def resolve_token() -> str:
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        try:
            result = subprocess.run(
                ["gh", "auth", "token", "--hostname", "github.com"],
                capture_output=True,
                text=True,
                timeout=20,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            result = None
        token = result.stdout.strip() if result is not None and result.returncode == 0 else None
    if not token or any(c.isspace() or ord(c) < 32 for c in token):
        raise RuntimeError(
            "GitHub credentials unavailable. Set GH_TOKEN or GITHUB_TOKEN, "
            "or sign in with 'gh auth login --hostname github.com'."
        )
    return token


def resolve_git_authorization(remote_url: str) -> RemoteGitAuthorization:
    if not remote_url.startswith("https://github.com/") or parse_repository(remote_url) is None:
        raise ValueError(
            "GitHub Git authorization requires a credential-free github.com HTTPS remote"
        )
    encoded = base64.b64encode(f"x-access-token:{resolve_token()}".encode()).decode("ascii")
    return RemoteGitAuthorization(f"Authorization: Basic {encoded}")
