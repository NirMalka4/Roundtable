"""Duplicate-safe registry for repository providers."""

from __future__ import annotations

import importlib
from collections.abc import Callable
from typing import Protocol, cast, runtime_checkable

from .model import (
    ChangeRequestIdentity,
    RemoteGitAuthorizationResolver,
    RepositoryIdentity,
)


@runtime_checkable
class RepositoryProvider(Protocol):
    id: str

    def canonicalize_remote(self, remote_url: str) -> str | None: ...

    def parse_repository(self, remote_url: str) -> RepositoryIdentity | None: ...

    def parse_change_request(self, value: str) -> ChangeRequestIdentity | None: ...


_PROVIDERS: dict[str, RepositoryProvider | str] = {
    "azure_devops": "roundtable.ado.provider:AzureDevOpsProvider",
    "github": "roundtable.github:GitHubProvider",
}
_GIT_AUTHORIZATION_RESOLVERS: dict[str, RemoteGitAuthorizationResolver | str] = {
    "azure_devops": "roundtable.ado_client:resolve_ado_git_authorization",
    "github": "roundtable.github:resolve_git_authorization",
}


def _load(value: object) -> object:
    if not isinstance(value, str):
        return value
    module, _, attribute = value.partition(":")
    return getattr(importlib.import_module(module), attribute)


def register_provider(name: str, provider: RepositoryProvider | str) -> None:
    if name in _PROVIDERS:
        raise ValueError(f"provider already registered: {name!r}")
    _PROVIDERS[name] = provider


def get_provider(name: str) -> RepositoryProvider:
    try:
        registered = _PROVIDERS[name]
    except KeyError:
        known = ", ".join(sorted(_PROVIDERS)) or "(none)"
        raise ValueError(f"unknown provider {name!r}; known providers: {known}") from None
    if isinstance(registered, str):
        registered = cast(Callable[[], RepositoryProvider], _load(registered))()
        _PROVIDERS[name] = registered
    return registered


def identify_repository(value: str) -> RepositoryIdentity:
    """Identify one full provider repository URL or fail provider validation."""
    matches = [
        identity
        for name in tuple(_PROVIDERS)
        if (identity := get_provider(name).parse_repository(value)) is not None
    ]
    if len(matches) != 1:
        raise ValueError("unsupported provider repository URL (use a credential-free full URL)")
    return matches[0]


def identify_change_request(value: str) -> ChangeRequestIdentity:
    """Identify one full provider change-request URL or fail provider validation."""
    matches = [
        identity
        for name in tuple(_PROVIDERS)
        if (identity := get_provider(name).parse_change_request(value)) is not None
    ]
    if len(matches) != 1:
        raise ValueError("unsupported provider pull-request URL (use a credential-free full URL)")
    return matches[0]


def register_git_authorization_resolver(
    name: str,
    resolver: RemoteGitAuthorizationResolver | str,
) -> None:
    if name in _GIT_AUTHORIZATION_RESOLVERS:
        raise ValueError(f"Git authorization resolver already registered: {name!r}")
    _GIT_AUTHORIZATION_RESOLVERS[name] = resolver


def get_git_authorization_resolver(name: str) -> RemoteGitAuthorizationResolver:
    try:
        registered = _GIT_AUTHORIZATION_RESOLVERS[name]
    except KeyError:
        raise ValueError(
            f"provider {name!r} does not support authenticated remote Git acquisition"
        ) from None
    if isinstance(registered, str):
        registered = cast(RemoteGitAuthorizationResolver, _load(registered))
        _GIT_AUTHORIZATION_RESOLVERS[name] = registered
    return registered


def canonicalize_remote(remote_url: str) -> str | None:
    for name in tuple(_PROVIDERS):
        if canonical := get_provider(name).canonicalize_remote(remote_url):
            return canonical
    return None
