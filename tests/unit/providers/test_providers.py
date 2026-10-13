from __future__ import annotations

import pickle

import pytest

from roundtable.providers import (
    ProviderId,
    RemoteGitAuthorization,
    RepositoryIdentity,
    get_git_authorization_resolver,
    get_provider,
    identify_change_request,
    identify_repository,
    register_git_authorization_resolver,
    register_provider,
)


def test_ado_provider_canonicalizes_all_supported_host_forms() -> None:
    provider = get_provider("azure_devops")
    assert (
        provider.canonicalize_remote("git@ssh.dev.azure.com:v3/Org/Project/Repo.git")
        == "dev.azure.com/org/project/repo"
    )
    assert (
        provider.canonicalize_remote("https://Org.visualstudio.com/Project/_git/Repo")
        == "dev.azure.com/org/project/repo"
    )


def test_provider_registration_is_duplicate_safe_and_unknown_is_loud() -> None:
    class Fake:
        id = "test_provider_contract"

        def canonicalize_remote(self, remote_url):
            return "fake.example/repo" if remote_url == "https://fake.example/repo" else None

        def parse_repository(self, remote_url):
            if remote_url != "https://fake.example/repo":
                return None
            return RepositoryIdentity(
                ProviderId(self.id),
                "fake.example",
                "repo",
                "repo",
                canonical_url=remote_url,
            )

        def parse_change_request(self, value):
            return None

    register_provider(Fake.id, Fake())
    register_git_authorization_resolver(
        Fake.id,
        lambda _url: RemoteGitAuthorization("Authorization: Fake test-token"),
    )
    assert identify_repository("https://fake.example/repo").provider == ProviderId(Fake.id)
    assert (
        get_git_authorization_resolver(Fake.id)("https://fake.example/repo").http_extra_header
        == "Authorization: Fake test-token"
    )
    with pytest.raises(ValueError, match="already registered"):
        register_provider(Fake.id, Fake())
    with pytest.raises(ValueError, match="already registered"):
        register_git_authorization_resolver(Fake.id, lambda _url: None)
    with pytest.raises(ValueError, match="unknown provider"):
        get_provider("absent_provider_contract")


def test_authorization_value_is_redacted_and_nonserializable() -> None:
    authorization = RemoteGitAuthorization("Authorization: Basic highly-sensitive")

    assert "highly-sensitive" not in repr(authorization)
    with pytest.raises(TypeError, match="ephemeral"):
        pickle.dumps(authorization)
    with pytest.raises(ValueError, match="complete Authorization header"):
        RemoteGitAuthorization("Basic incomplete")


def test_provider_url_identification_is_exact_and_unsupported_hosts_are_rejected() -> None:
    with pytest.raises(ValueError, match="unsupported provider repository URL"):
        identify_repository("https://evil.example/dev.azure.com/org/project/_git/repo")
    with pytest.raises(ValueError, match="unsupported provider pull-request URL"):
        identify_change_request("https://github.com/example/repo/pull/1")
