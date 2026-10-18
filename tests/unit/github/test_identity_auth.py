from __future__ import annotations

import base64
import pickle
import subprocess
from types import SimpleNamespace

import pytest

from roundtable.github import GitHubError, GitHubProvider, parse_change_request, parse_repository
from roundtable.github.auth import resolve_git_authorization, resolve_token
from roundtable.providers import get_provider, identify_change_request, identify_repository

from .conftest import PR_URL, SOURCE, TARGET, TARGET_REF_PATH, FakeClient, pr_body


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/Contoso/ExampleRepo",
        "https://github.com/contoso/ExampleRepo.git",
        "git@github.com:contoso/ExampleRepo.git",
        "ssh://git@github.com/contoso/ExampleRepo.git",
    ],
)
def test_repository_forms_have_one_credential_free_identity(url):
    identity = identify_repository(url)
    assert str(identity.provider) == "github"
    assert identity.host == "github.com"
    assert identity.locator == "contoso/examplerepo"
    assert get_provider("github").canonicalize_remote(url) == "github.com/contoso/examplerepo"
    assert identity.canonical_url.startswith("https://github.com/")
    assert "@" not in identity.canonical_url
    assert not identity.extensions


@pytest.mark.parametrize(
    "url",
    [
        "http://github.com/contoso/ExampleRepo/pull/7",
        "https://github.com.evil.example/contoso/ExampleRepo/pull/7",
        "https://enterprise.example/contoso/ExampleRepo/pull/7",
        "https://token@github.com/contoso/ExampleRepo/pull/7",
        "https://github.com:443/contoso/ExampleRepo/pull/7",
        "https://github.com/contoso/ExampleRepo/pull/0",
        "https://github.com/contoso/ExampleRepo/pull/７",
        "https://github.com/contoso/ExampleRepo/pull/7/files",
        "https://github.com/contoso/ExampleRepo/pull/7?token=secret",
        "https://github.com/contoso/ExampleRepo/pull/7#fragment",
        "https://github.com/contoso%2Fother/ExampleRepo/pull/7",
        " https://github.com/contoso/ExampleRepo/pull/7",
        "https://github.com//contoso/ExampleRepo/pull/7",
        "https://github.com/contoso/../pull/7",
    ],
)
def test_pr_identity_rejects_nonexact_or_unsafe_coordinates(url):
    assert parse_change_request(url) is None


def test_pr_has_neutral_identity_and_no_fabricated_ado_coordinates():
    identity = identify_change_request(PR_URL)
    assert identity.locator == "7"
    assert identity.canonical_url == PR_URL
    assert identity.repository.extensions == {}
    assert parse_repository("https://github.com:bad/contoso/repo") is None


@pytest.mark.parametrize("fork", [False, True])
def test_metadata_pins_head_and_base_never_synthetic_merge(fork):
    client = FakeClient()
    client.metadata = pr_body(fork=fork)
    metadata = GitHubProvider(client).fetch_metadata(identify_change_request(PR_URL))
    assert metadata.source_commit_sha == SOURCE
    assert metadata.target_commit_sha == TARGET
    assert metadata.source_commit_sha != client.metadata["merge_commit_sha"]
    assert metadata.title == "Synthetic change"
    assert metadata.source_branch == "feature" and metadata.target_branch == "main"
    assert metadata.state == "open"
    assert metadata.description == "Mock PR context"
    assert metadata.head_repository.locator == (
        "fork-owner/examplerepo" if fork else "contoso/examplerepo"
    )
    assert client.calls == [
        ("GET", "/repos/contoso/examplerepo/pulls/7"),
        ("GET", TARGET_REF_PATH),
    ]


def test_new_capture_distinguishes_historical_PR_base_from_authoritative_target(client):
    client.refs[TARGET_REF_PATH]["object"]["sha"] = "d" * 40
    metadata = GitHubProvider(client).fetch_metadata(identify_change_request(PR_URL))
    assert metadata.target_commit_sha == "d" * 40
    assert metadata.source_commit_sha == SOURCE
    assert client.metadata["base"]["sha"] == TARGET


def test_PR_metadata_catching_up_does_not_change_captured_authoritative_target(client):
    provider = GitHubProvider(client)
    identity = identify_change_request(PR_URL)
    new_target = "d" * 40
    client.refs[TARGET_REF_PATH]["object"]["sha"] = new_target
    before = provider.fetch_metadata(identity)
    client.metadata["base"]["sha"] = new_target
    metadata = provider.fetch_metadata(identity)
    assert metadata.target_commit_sha == new_target and metadata.source_commit_sha == SOURCE
    assert metadata.target_branch == "main"
    assert metadata == before


@pytest.mark.parametrize(
    "reference",
    [
        None,
        [],
        {},
        {"ref": "refs/heads/main"},
        {"ref": "refs/heads/other", "object": {"type": "commit", "sha": TARGET}},
        {"ref": "refs/heads/main", "object": {"type": "tag", "sha": TARGET}},
        {"ref": "refs/heads/main", "object": {"type": "commit", "sha": "short"}},
        {"ref": "refs/heads/main", "object": None},
    ],
)
def test_new_capture_requires_a_valid_exact_target_commit_reference(client, reference):
    client.refs[TARGET_REF_PATH] = reference
    with pytest.raises(GitHubError, match="invalid live GitHub target ref"):
        GitHubProvider(client).fetch_metadata(identify_change_request(PR_URL))


@pytest.mark.parametrize("status", [403, 404, 429, None])
def test_new_capture_never_falls_back_when_live_ref_read_fails(client, status):
    client.ref_error = GitHubError("synthetic read failure", status=status)
    with pytest.raises(GitHubError, match="Cannot verify live GitHub target ref") as error:
        GitHubProvider(client).fetch_metadata(identify_change_request(PR_URL))
    assert error.value.status == status


def test_target_ref_read_encodes_branch_names_without_retargeting_the_request(client):
    branch = "release/topic#1%"
    path = "/repos/contoso/examplerepo/git/ref/heads/release%2Ftopic%231%25"
    client.metadata["base"]["ref"] = branch
    client.refs[path] = {
        "ref": f"refs/heads/{branch}",
        "object": {"type": "commit", "sha": TARGET},
    }
    metadata = GitHubProvider(client).fetch_metadata(identify_change_request(PR_URL))
    assert metadata.target_branch == branch and metadata.target_commit_sha == TARGET
    assert client.calls[-1] == ("GET", path)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda body: body["head"].pop("sha"),
        lambda body: body["base"].update(sha="short"),
        lambda body: body.update(number=8),
        lambda body: body["base"]["repo"].update(html_url="https://github.com/another/repo"),
        lambda body: body["head"].update(ref=""),
        lambda body: body.update(title=42),
        lambda body: body.update(body={}),
        lambda body: body.update(state="unknown"),
        lambda body: body["head"].update(repo={}),
        lambda body: body["head"]["repo"].update(html_url="https://evil.example/contoso/repo"),
    ],
)
def test_bad_metadata_fails_closed(client, mutate):
    mutate(client.metadata)
    with pytest.raises(RuntimeError, match="inconsistent"):
        GitHubProvider(client).fetch_metadata(identify_change_request(PR_URL))


@pytest.mark.parametrize(
    ("gh", "github", "expected"),
    [
        ("first-secret", "second-secret", "first-secret"),
        ("", "second-secret", "second-secret"),
    ],
)
def test_environment_tokens_work_without_gh(monkeypatch, gh, github, expected):
    monkeypatch.setenv("GH_TOKEN", gh)
    monkeypatch.setenv("GITHUB_TOKEN", github)
    monkeypatch.setattr(subprocess, "run", lambda *_a, **_k: pytest.fail("gh must not run"))
    assert resolve_token() == expected
    authorization = resolve_git_authorization("https://github.com/contoso/ExampleRepo.git")
    value = authorization.http_extra_header.removeprefix("Authorization: Basic ")
    assert base64.b64decode(value).decode() == f"x-access-token:{expected}"
    assert expected not in repr(authorization)
    with pytest.raises(TypeError):
        pickle.dumps(authorization)


def test_existing_gh_signin_is_last_resort(monkeypatch):
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=0, stdout="signin-secret\n")

    monkeypatch.setattr(subprocess, "run", run)
    assert resolve_token() == "signin-secret"
    assert calls[0][0] == ["gh", "auth", "token", "--hostname", "github.com"]
    assert calls[0][1]["capture_output"] is True


@pytest.mark.parametrize(
    "failure", [FileNotFoundError("secret"), subprocess.TimeoutExpired("secret", 1), None]
)
def test_missing_credentials_and_cli_failures_are_sanitized(monkeypatch, failure):
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)

    def run(*args, **kwargs):
        if failure:
            raise failure
        return SimpleNamespace(returncode=1, stdout="secret", stderr="secret")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(RuntimeError, match="credentials unavailable") as error:
        resolve_token()
    assert "secret" not in str(error.value)


@pytest.mark.parametrize(
    "remote",
    [
        "https://github.com.evil.example/contoso/repo",
        "https://secret@github.com/contoso/repo",
        "ssh://git@github.com/contoso/repo",
        "https://github.com:443/contoso/repo",
    ],
)
def test_git_auth_never_resolves_credentials_for_unsafe_destinations(monkeypatch, remote):
    monkeypatch.setattr(
        "roundtable.github.auth.resolve_token", lambda: pytest.fail("must reject before token")
    )
    with pytest.raises(ValueError):
        resolve_git_authorization(remote)
