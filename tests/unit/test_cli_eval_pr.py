from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from roundtable import cli
from roundtable.decision import EXIT_CLEAN, EXIT_ERROR, EXIT_FINDINGS
from roundtable.evaluation import (
    DraftPullRequest,
    EvaluationError,
    EvaluationRepository,
    EvaluationRevision,
)

PR_URL = "https://dev.azure.com/org/project/_git/repo/pullrequest/42"
REPO_URL = "https://dev.azure.com/org/project/_git/repo"


def _args(tmp_path: Path) -> SimpleNamespace:
    return SimpleNamespace(
        from_pr=PR_URL,
        from_merge_commit=None,
        from_commit=None,
        repo=None,
        at_commit=None,
        base=None,
        name="reproduce-finding",
        artifacts_dir=str(tmp_path / "artifacts"),
        dump_prompts=True,
        session_reuse=True,
        max_attempts=None,
        concurrency=None,
    )


def _revision(*, source_tip: str | None = None) -> EvaluationRevision:
    return EvaluationRevision(
        repository=EvaluationRepository(
            org="org",
            project="project",
            name="repo",
            host="dev.azure.com",
            remote_url=REPO_URL,
        ),
        source_sha="c" * 40,
        base_sha="b" * 40,
        source_label="PR 42",
        source_tip_sha=source_tip,
    )


def _stub_eval_workspace(monkeypatch, tmp_path: Path, revision: EvaluationRevision) -> list[str]:
    events: list[str] = []
    workspace = SimpleNamespace(path=tmp_path, cleanup=lambda: events.append("cleanup"))
    monkeypatch.setattr(cli, "_resolve_evaluation_source", lambda _args: revision)
    monkeypatch.setattr(
        cli,
        "_resolve_runtime_preflight_or_report",
        lambda *_args: SimpleNamespace(),
    )
    monkeypatch.setattr(cli, "_resolve_evaluation_workspace", lambda _revision: workspace)
    monkeypatch.setattr(cli, "resolve_commit", lambda _repo, value: value)
    return events


def test_eval_pr_orders_review_stage_draft_and_publication(monkeypatch, tmp_path: Path) -> None:
    events = _stub_eval_workspace(monkeypatch, tmp_path, _revision())
    session = tmp_path / "artifacts" / "session"

    def run_review(args):
        events.append("review")
        assert args.pr is None
        assert args.base_branch == "b" * 40
        args._result_callback(
            SimpleNamespace(
                persist=SimpleNamespace(session_dir=session),
                verdict=SimpleNamespace(verdict="REJECT"),
                exit_code=EXIT_FINDINGS,
            )
        )
        return EXIT_FINDINGS

    monkeypatch.setattr(cli, "_cmd_review", run_review)
    monkeypatch.setattr(
        cli,
        "stage_evaluation_refs",
        lambda *_args: events.append("stage"),
    )
    monkeypatch.setattr(
        cli,
        "create_draft_pull_request",
        lambda *_args: (
            events.append("create") or DraftPullRequest(123, f"{REPO_URL}/pullrequest/123")
        ),
    )
    monkeypatch.setattr(
        cli,
        "_run_publish_for_session",
        lambda *_args, **_kwargs: events.append("publish") or EXIT_CLEAN,
    )

    assert cli._cmd_eval_pr(_args(tmp_path)) == EXIT_CLEAN
    assert events == ["review", "stage", "create", "publish", "cleanup"]


def test_pr_description_is_not_carried_into_evaluation_revision(monkeypatch) -> None:
    monkeypatch.setattr(
        cli,
        "fetch_pr_metadata",
        lambda _pr: SimpleNamespace(
            title="Finding the reviewers must discover",
            description="SECRET BIASING DESCRIPTION",
            source_commit_sha="c" * 40,
            target_commit_sha="b" * 40,
        ),
    )

    revision = cli._resolve_evaluation_source(
        SimpleNamespace(
            from_pr=PR_URL,
            from_merge_commit=None,
            from_commit=None,
            repo=None,
            at_commit=None,
            base=None,
        )
    )

    assert revision.source_label == "PR 42"
    assert "SECRET" not in repr(revision)


def test_eval_pr_review_failure_has_no_remote_mutation(monkeypatch, tmp_path: Path) -> None:
    events = _stub_eval_workspace(monkeypatch, tmp_path, _revision())

    def failed_review(args):
        events.append("review")
        args._result_callback(
            SimpleNamespace(
                persist=SimpleNamespace(session_dir=tmp_path / "session"),
                verdict=SimpleNamespace(verdict="UNKNOWN"),
                exit_code=EXIT_ERROR,
            )
        )
        return EXIT_ERROR

    monkeypatch.setattr(cli, "_cmd_review", failed_review)
    monkeypatch.setattr(
        cli,
        "stage_evaluation_refs",
        lambda *_args: events.append("stage"),
    )

    assert cli._cmd_eval_pr(_args(tmp_path)) == EXIT_ERROR
    assert events == ["review", "cleanup"]


def test_eval_pr_capability_failure_stops_before_workspace(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(cli, "_resolve_evaluation_source", lambda _args: _revision())
    monkeypatch.setattr(cli, "_resolve_runtime_preflight_or_report", lambda *_args: None)
    monkeypatch.setattr(
        cli,
        "_resolve_evaluation_workspace",
        lambda *_args: pytest.fail("capability failure must stop before workspace creation"),
    )

    assert cli._cmd_eval_pr(_args(tmp_path)) == EXIT_ERROR


def test_eval_pr_sync_failure_stops_before_review(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(cli, "_resolve_evaluation_source", lambda _args: _revision())
    monkeypatch.setattr(
        cli,
        "_resolve_runtime_preflight_or_report",
        lambda *_args: SimpleNamespace(),
    )
    monkeypatch.setattr(
        cli,
        "_resolve_evaluation_workspace",
        lambda *_args: (_ for _ in ()).throw(RuntimeError("injected sync failure")),
    )
    monkeypatch.setattr(
        cli,
        "_run_evaluation_workspace",
        lambda *_args: pytest.fail("sync failure must stop before review"),
    )

    assert cli._cmd_eval_pr(_args(tmp_path)) == EXIT_ERROR


def test_evaluation_rejects_disguised_or_local_repository_inputs(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unsupported provider repository URL"):
        cli._evaluation_repo_from_remote("https://evil.example/dev.azure.com/org/project/_git/repo")
    with pytest.raises(ValueError, match="unsupported provider repository URL"):
        cli._evaluation_repository_input(str(tmp_path))


def test_eval_pr_parser_requires_repo_url_for_commit_mode() -> None:
    args = cli.build_parser().parse_args(
        ["eval-pr", "--from-commit", "a" * 40, "--base", "b" * 40, "--name", "test"]
    )
    assert cli._cmd_eval_pr(args) == EXIT_ERROR


def test_pr_checkpoint_keeps_target_and_acquires_source_tip(monkeypatch) -> None:
    checkpoint = "35ca335cf8bdde7b61b3063f7b2b3b7ceacf4694"
    target = "0c46ad58baa9c7791fdfb799690bdb182bc20100"
    source_tip = "4d0fc7459520da36257ed5d2dada39970ae82655"
    monkeypatch.setattr(
        cli,
        "fetch_pr_metadata",
        lambda _pr: SimpleNamespace(
            source_commit_sha=source_tip,
            target_commit_sha=target,
        ),
    )
    args = SimpleNamespace(
        from_pr=PR_URL,
        from_merge_commit=None,
        from_commit=None,
        repo=None,
        at_commit=checkpoint,
        base=None,
    )

    revision = cli._resolve_evaluation_source(args)

    assert revision.source_sha == checkpoint
    assert revision.base_sha == target
    assert revision.source_tip_sha == source_tip
    assert revision.mode == "pr-checkpoint"

    captured = {}
    monkeypatch.setattr(cli, "get_settings", lambda: SimpleNamespace(workspace=object()))
    monkeypatch.setattr(
        cli,
        "build_review_workspace",
        lambda request, **_kwargs: captured.setdefault("request", request) or SimpleNamespace(),
    )
    cli._resolve_evaluation_workspace(revision)
    assert captured["request"].mode == "remote"
    assert captured["request"].additional_commit_shas == (source_tip,)


def test_merge_commit_mode_requires_repository_url_and_resolves_pr_pair(monkeypatch) -> None:
    merge = "d" * 40
    source = "c" * 40
    target = "b" * 40
    monkeypatch.setattr(
        cli,
        "fetch_pr_by_merge_commit",
        lambda _repository, _sha: (
            SimpleNamespace(pr_id=55),
            SimpleNamespace(source_commit_sha=source, target_commit_sha=target),
        ),
    )
    args = SimpleNamespace(
        from_pr=None,
        from_merge_commit=merge,
        from_commit=None,
        repo=REPO_URL,
        at_commit=None,
        base=None,
    )

    revision = cli._resolve_evaluation_source(args)

    assert revision.source_sha == source
    assert revision.base_sha == target
    assert revision.resolved_pr_id == 55
    assert revision.mode == "merge-commit"


def test_from_pr_rejects_repo_argument() -> None:
    args = _args(Path("."))
    args.repo = REPO_URL
    with pytest.raises(EvaluationError, match="cannot be combined"):
        cli._resolve_evaluation_source(args)
