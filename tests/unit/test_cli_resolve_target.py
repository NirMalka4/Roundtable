"""CLI composition tests for URL-only remote and explicit local acquisition."""

from __future__ import annotations

import argparse
from pathlib import Path
from types import SimpleNamespace

import pytest

from roundtable import cli
from roundtable.decision import EXIT_BAD_ARGS
from roundtable.inputs import WorkspaceError
from roundtable.providers import (
    ChangeRequestIdentity,
    ProviderId,
    RepositoryIdentity,
)

PR_URL = "https://dev.azure.com/org/project/_git/repo/pullrequest/42"
REPO_URL = "https://dev.azure.com/org/project/_git/repo"


def _args(*, pr: str | None, repo: str | None = None) -> argparse.Namespace:
    return argparse.Namespace(repo=repo, pr=pr, artifacts_dir=None, base_branch=None)


def _change_request() -> ChangeRequestIdentity:
    repository = RepositoryIdentity(
        ProviderId("azure_devops"),
        "dev.azure.com",
        "org/project/repo",
        "repo",
        canonical_url=REPO_URL,
        extensions={"organization": "org", "project": "project"},
    )
    return ChangeRequestIdentity(repository, "42", "42", canonical_url=PR_URL)


def _stub_common(monkeypatch, tmp_path: Path) -> list:
    monkeypatch.setattr(cli, "reconcile_orphans", lambda _settings: [])
    monkeypatch.setattr(cli, "get_settings", lambda: SimpleNamespace(workspace=object()))
    built: list = []

    def build(request, **_kwargs):
        built.append(request)
        return SimpleNamespace(
            path=tmp_path / "managed-worktree",
            mode="managed-snapshot",
            source_sha="a" * 40,
            base_sha="b" * 40,
            cleanup=lambda: None,
        )

    monkeypatch.setattr(cli, "build_review_workspace", build)
    return built


def test_resolve_pr_url_bootstraps_without_inspecting_a_local_repo(
    monkeypatch, tmp_path: Path
) -> None:
    built = _stub_common(monkeypatch, tmp_path)
    calls: list[str] = []
    monkeypatch.setattr(cli, "detect_repos", lambda path: calls.append(path) or [])
    pr = SimpleNamespace(
        pr_id=42,
        repo_name="repo",
        org="org",
        project="project",
        host="dev.azure.com",
    )
    monkeypatch.setattr(
        cli,
        "_provider_pr_reference",
        lambda *_args: (pr, _change_request()),
    )
    monkeypatch.setattr(cli, "get_git_authorization_resolver", lambda _provider: lambda _url: None)
    monkeypatch.setattr(
        cli,
        "fetch_pr_metadata",
        lambda _pr: SimpleNamespace(
            source_branch="feature",
            target_branch="main",
            source_commit_sha="a" * 40,
            target_commit_sha="b" * 40,
        ),
    )

    target = cli._resolve_review_target(_args(pr=PR_URL), tmp_path / "artifacts")

    assert target.pr is pr
    assert built[0].mode == "remote"
    assert built[0].repo_path is None
    assert built[0].remote_url == REPO_URL
    assert target.repo.name == "repo"
    assert target.repo.remote_url == REPO_URL
    assert target.repo.branch is None
    assert calls == []


def test_resolve_local_mode_builds_exact_local_request(monkeypatch, tmp_path: Path) -> None:
    built = _stub_common(monkeypatch, tmp_path)
    repository = SimpleNamespace(
        name="Local",
        branch="feat",
        remote_url="https://github.com/example/repo.git",
        root_path=str(tmp_path),
    )
    monkeypatch.setattr(cli, "detect_repos", lambda _path: [repository])
    monkeypatch.setattr(cli, "_resolve_verify_base", lambda *_args: "main")
    monkeypatch.setattr(cli, "resolve_target_ref", lambda *_args: "main")
    results = iter(("a" * 40, "b" * 40))
    monkeypatch.setattr(
        cli, "run_git", lambda *_args, **_kwargs: SimpleNamespace(stdout=next(results))
    )

    target = cli._resolve_review_target(
        _args(pr=None, repo=str(tmp_path)),
        tmp_path / "artifacts",
    )

    assert target.repo is repository
    assert built[0].mode == "local"
    assert built[0].remote_url is None
    assert built[0].repository is None


def test_remote_review_rejects_a_positional_local_repo(tmp_path: Path) -> None:
    with pytest.raises(WorkspaceError, match="cannot be combined"):
        cli._resolve_review_target(
            _args(pr=PR_URL, repo=str(tmp_path)),
            tmp_path / "artifacts",
        )


def test_review_and_inputs_parsers_default_local_path_but_remote_url_needs_none() -> None:
    parser = cli.build_parser()
    review = parser.parse_args(["review", "--pr", PR_URL])
    inputs = parser.parse_args(["inputs", "--pr", PR_URL])
    local_inputs = parser.parse_args(["inputs"])

    assert review.repo is None
    assert inputs.repo is None
    assert local_inputs.repo is None


def test_numeric_pr_form_fails_provider_url_validation_before_preflight(capsys) -> None:
    args = cli.build_parser().parse_args(["review", "--pr", "42"])

    assert cli._cmd_review(args) == EXIT_BAD_ARGS
    assert "unsupported provider pull-request URL" in capsys.readouterr().err
