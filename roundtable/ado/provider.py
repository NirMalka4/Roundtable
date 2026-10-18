"""Azure DevOps repository-provider adapter."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import quote, unquote, urlsplit

from roundtable.providers import (
    ChangeRequestIdentity,
    ChangeRequestMetadata,
    ProviderId,
    RepositoryIdentity,
)

_SCP_REMOTE = re.compile(
    r"^(?:git@)?(?P<host>ssh\.dev\.azure\.com|vs-ssh\.visualstudio\.com):"
    r"v3/(?P<org>[^/\s]+)/(?P<project>[^/\s]+)/(?P<repo>[^/\s]+)$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class _Coordinates:
    host: str
    org: str
    project: str
    repository: str
    pr_id: str | None = None


def _decode(value: str) -> str:
    if re.search(r"%(?![0-9a-fA-F]{2})", value):
        raise ValueError("Azure DevOps URL contains malformed percent-encoding")
    return unquote(value)


def _https_clone_url(coords: _Coordinates) -> str:
    return (
        "https://dev.azure.com/"
        f"{quote(coords.org, safe='')}/{quote(coords.project, safe='')}/_git/"
        f"{quote(coords.repository, safe='')}"
    )


def _https_coordinates(value: str, *, change_request: bool) -> _Coordinates | None:
    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        return None
    if (
        parsed.scheme.lower() not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        return None
    host = parsed.hostname.lower()
    parts = [part for part in parsed.path.split("/") if part]
    if host == "dev.azure.com":
        if len(parts) >= 2 and parts[1].lower() == "defaultcollection":
            parts.pop(1)
        if len(parts) < 4:
            return None
        org, project, marker, repository, *tail = parts
    elif host.endswith(".visualstudio.com") and host.count(".") == 2:
        org = host.removesuffix(".visualstudio.com")
        if parts and parts[0].lower() == "defaultcollection":
            parts.pop(0)
        if len(parts) < 3:
            return None
        project, marker, repository, *tail = parts
    else:
        return None
    expected_tail = 2 if change_request else 0
    if marker.lower() != "_git" or len(tail) != expected_tail:
        return None
    pr_id = None
    if change_request:
        if tail[0].lower() != "pullrequest" or not tail[1].isdigit() or int(tail[1]) <= 0:
            return None
        pr_id = tail[1]
    try:
        return _Coordinates(
            host=host,
            org=_decode(org),
            project=_decode(project),
            repository=_decode(repository).removesuffix(".git"),
            pr_id=pr_id,
        )
    except ValueError:
        return None


def _repository_coordinates(value: str) -> _Coordinates | None:
    if coords := _https_coordinates(value, change_request=False):
        return coords
    match = _SCP_REMOTE.fullmatch(value.strip())
    if match is not None:
        host = match.group("host").lower()
        org = _decode(match.group("org"))
        return _Coordinates(
            host="dev.azure.com" if host == "ssh.dev.azure.com" else f"{org}.visualstudio.com",
            org=org,
            project=_decode(match.group("project")),
            repository=_decode(match.group("repo")).removesuffix(".git"),
        )
    try:
        parsed = urlsplit(value.strip())
    except ValueError:
        return None
    if parsed.scheme.lower() != "ssh" or parsed.hostname not in {
        "ssh.dev.azure.com",
        "vs-ssh.visualstudio.com",
    }:
        return None
    parts = [part for part in parsed.path.split("/") if part]
    if len(parts) != 4 or parts[0].lower() != "v3":
        return None
    org, project, repository = (_decode(part) for part in parts[1:])
    return _Coordinates(
        host=(
            "dev.azure.com" if parsed.hostname == "ssh.dev.azure.com" else f"{org}.visualstudio.com"
        ),
        org=org,
        project=project,
        repository=repository.removesuffix(".git"),
    )


def _identity(coords: _Coordinates) -> RepositoryIdentity:
    return RepositoryIdentity(
        provider=ProviderId("azure_devops"),
        host=coords.host,
        locator=f"{coords.org}/{coords.project}/{coords.repository}",
        display_name=coords.repository,
        canonical_url=_https_clone_url(coords),
        extensions={"organization": coords.org, "project": coords.project},
    )


class AzureDevOpsProvider:
    id = "azure_devops"

    def fetch_metadata(self, identity: ChangeRequestIdentity) -> ChangeRequestMetadata:
        from roundtable.inputs import parse_pr_reference

        from .metadata import fetch_pr_metadata

        if identity.canonical_url is None:
            raise ValueError("Azure DevOps PR identity requires a canonical URL")
        return fetch_pr_metadata(parse_pr_reference(identity.canonical_url))

    def parse_repository(self, remote_url: str) -> RepositoryIdentity | None:
        coords = _repository_coordinates(remote_url)
        return _identity(coords) if coords is not None else None

    def canonicalize_remote(self, remote_url: str) -> str | None:
        coords = _repository_coordinates(remote_url)
        if coords is None:
            return None
        return f"dev.azure.com/{coords.org}/{coords.project}/{coords.repository}".lower()

    def parse_change_request(self, value: str) -> ChangeRequestIdentity | None:
        coords = _https_coordinates(value, change_request=True)
        if coords is None or coords.pr_id is None:
            return None
        repository = _identity(coords)
        canonical = f"{repository.canonical_url}/pullrequest/{coords.pr_id}"
        return ChangeRequestIdentity(
            repository=repository,
            locator=coords.pr_id,
            display_id=coords.pr_id,
            canonical_url=canonical,
        )


__all__ = ["AzureDevOpsProvider"]
