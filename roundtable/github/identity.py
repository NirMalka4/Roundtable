"""Strict GitHub.com identities; never retain credentials or arbitrary hosts."""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from roundtable.providers import ChangeRequestIdentity, ProviderId, RepositoryIdentity

_OWNER = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
_REPO = re.compile(r"[A-Za-z0-9_.-]{1,100}")


def _parts(value: str, *, pr: bool) -> list[str] | None:
    if not isinstance(value, str):
        return None
    if value != value.strip() or any(c.isspace() or ord(c) < 32 for c in value):
        return None
    if not pr and value.startswith("git@github.com:"):
        value = "ssh://git@github.com/" + value[len("git@github.com:") :]
    try:
        url = urlsplit(value)
        valid_user = url.username is None or (
            not pr and url.scheme == "ssh" and url.username == "git"
        )
        if (
            url.hostname != "github.com"
            or url.port is not None
            or url.password is not None
            or not valid_user
            or url.query
            or url.fragment
            or url.scheme not in ({"https"} if pr else {"https", "ssh"})
        ):
            return None
    except ValueError:
        return None
    parts = url.path.removeprefix("/").removesuffix("/").split("/")
    if len(parts) != (4 if pr else 2):
        return None
    if not pr:
        parts[1] = parts[1].removesuffix(".git")
    owner, repo = parts[:2]
    if not _OWNER.fullmatch(owner) or not _REPO.fullmatch(repo) or repo in {".", ".."}:
        return None
    if pr and (
        parts[2] != "pull" or not parts[3].isascii() or not parts[3].isdigit() or int(parts[3]) <= 0
    ):
        return None
    return parts


def parse_repository(value: str) -> RepositoryIdentity | None:
    parts = _parts(value, pr=False)
    if parts is None:
        return None
    owner, repo = parts
    return RepositoryIdentity(
        ProviderId("github"),
        "github.com",
        f"{owner}/{repo}".lower(),
        repo,
        f"https://github.com/{owner}/{repo}.git",
    )


def parse_change_request(value: str) -> ChangeRequestIdentity | None:
    parts = _parts(value, pr=True)
    if parts is None:
        return None
    owner, repo, _, number = parts
    repository = parse_repository(f"https://github.com/{owner}/{repo}")
    assert repository is not None
    return ChangeRequestIdentity(
        repository,
        str(int(number)),
        str(int(number)),
        f"https://github.com/{owner}/{repo}/pull/{int(number)}",
    )


def api_path(identity: ChangeRequestIdentity) -> str:
    return f"/repos/{identity.repository.locator}/pulls/{identity.locator}"
