from __future__ import annotations

import argparse
import json
from types import SimpleNamespace

import pytest

from roundtable import cli
from roundtable.delivery import PublicationTarget, PublishOptions, UnpublishOptions
from roundtable.github import GitHubError, GitHubProvider, parse_change_request
from roundtable.inputs import (
    ReplayError,
    capture_replay_context,
    load_replay_session,
    load_review_baseline,
    restore_replay_session,
)
from roundtable.settings import WorkspaceSettings
from roundtable.types import ReviewScope, review_input_sha
from tests.unit.inputs.test_replay import _git, _repository

from .conftest import PR_URL, SOURCE, TARGET, TARGET_REF_PATH


@pytest.mark.parametrize("command", ["inputs", "review"])
def test_PR_help_exposes_both_providers_and_credential_sources(command, capsys):
    with pytest.raises(SystemExit) as exit:
        cli.build_parser().parse_args([command, "--help"])
    assert exit.value.code == 0
    help_text = capsys.readouterr().out
    assert all(
        value in help_text
        for value in (
            "Azure DevOps",
            "GitHub.com",
            "GH_TOKEN/GITHUB_TOKEN",
            "ROUNDTABLE_ADO_PAT/AZURE_DEVOPS_PAT",
            "gh sign-in",
        )
    )


@pytest.mark.parametrize("fork", [False, True])
@pytest.mark.parametrize("target_sha", [TARGET, "d" * 40])
def test_URL_only_acquisition_requests_exact_PR_commits_with_fork_supported(
    monkeypatch, tmp_path, client, fork, target_sha
):
    import roundtable.providers.registry as registry

    if fork:
        client.metadata["head"]["repo"]["html_url"] = "https://github.com/fork-owner/ExampleRepo"
    client.refs[TARGET_REF_PATH]["object"]["sha"] = target_sha
    monkeypatch.setitem(registry._PROVIDERS, "github", GitHubProvider(client))
    monkeypatch.setattr(cli, "get_settings", lambda: SimpleNamespace(workspace=object()))
    monkeypatch.setattr(cli, "reconcile_orphans", lambda _: [])
    monkeypatch.setattr(cli, "detect_repos", lambda path: [])
    requests = []

    def build(request, **kwargs):
        requests.append(request)
        return SimpleNamespace(path=tmp_path, cleanup=lambda: None)

    monkeypatch.setattr(cli, "build_review_workspace", build)
    target = cli._resolve_review_target(
        argparse.Namespace(pr=PR_URL, repo=None),
        tmp_path / "artifacts",
    )
    assert target.pr == parse_change_request(PR_URL)
    assert requests[0].mode == "remote"
    assert requests[0].remote_url == "https://github.com/contoso/ExampleRepo.git"
    assert requests[0].source_sha == SOURCE and requests[0].base_sha == target_sha
    assert requests[0].repo_path is None
    assert requests[0].repository.locator == "contoso/examplerepo"
    assert requests[0].authorization_resolver is not None
    assert target.repo.name == "ExampleRepo"
    assert target.repo.remote_url == "https://github.com/contoso/ExampleRepo.git"
    assert target.metadata.target_commit_sha == target_sha
    assert client.metadata["base"]["sha"] == TARGET


@pytest.mark.parametrize("command", ["inputs", "review"])
def test_unavailable_live_target_refuses_new_inputs_and_review_before_workspace_acquisition(
    monkeypatch,
    tmp_path,
    client,
    command,
    capsys,
):
    import roundtable.providers.registry as registry

    client.ref_error = GitHubError("synthetic ref read failure", status=403)
    monkeypatch.setitem(registry._PROVIDERS, "github", GitHubProvider(client))
    monkeypatch.setattr(cli, "get_settings", lambda: SimpleNamespace(workspace=object()))
    monkeypatch.setattr(cli, "reconcile_orphans", lambda _: [])
    monkeypatch.setattr(
        cli,
        "build_review_workspace",
        lambda *_a, **_k: pytest.fail("unverified target acquired"),
    )
    args = argparse.Namespace(pr=PR_URL, repo=None)
    if command == "inputs":
        assert cli._cmd_inputs(args) == cli.EXIT_ERROR
        assert "Cannot verify live GitHub target ref" in capsys.readouterr().err
    else:
        with pytest.raises(RuntimeError, match="Cannot verify live GitHub target ref"):
            cli._resolve_review_target(args, tmp_path / "artifacts")
    assert not (tmp_path / "artifacts").exists()


@pytest.mark.parametrize(
    "tamper",
    [
        ("prId", 8),
        ("provider", "azure_devops"),
        ("provider", None),
        ("mode", "branch"),
        ("remoteUrl", "https://github.com/other/repo.git"),
        ("providerRepository", {}),
    ],
)
def test_github_full_incremental_and_exact_replay_keep_neutral_identity(
    tmp_path,
    monkeypatch,
    configuration,
    tamper,
):
    repo, base, source = _repository(tmp_path)
    pr = parse_change_request(PR_URL)
    descriptor = SimpleNamespace(
        name="ExampleRepo", remote_url=pr.repository.canonical_url, branch=None
    )
    workspace = SimpleNamespace(
        path=repo,
        mode="managed-snapshot",
        source_sha=source,
        base_sha=base,
        target=SimpleNamespace(
            repository=SimpleNamespace(cache_key="verified-github-key"),
            acquisition=SimpleNamespace(
                provenance=SimpleNamespace(value="provider_verified_remote")
            ),
        ),
    )
    metadata = SimpleNamespace(
        source_commit_sha=source,
        target_commit_sha=base,
        source_branch="feature",
        target_branch="main",
        title="Synthetic PR",
        description="Mock context",
    )
    args = argparse.Namespace(pr=PR_URL)
    monkeypatch.setattr(
        cli, "resolve_ado_identities", lambda **_: pytest.fail("GitHub must not enrich with ADO")
    )
    _context, header, mcp, payloads, files, identities, subject = cli._build_review_context(
        args,
        descriptor,
        workspace,
        pr,
        metadata,
    )
    assert files == ["tracked.txt"]
    assert identities == [] and mcp.ado_org is None
    assert subject["provider"] == "github" and subject["prUrl"] == PR_URL
    assert subject["sourceSha"] == source and subject["baseSha"] == base
    assert not subject["providerRepository"].get("extensions")
    session = tmp_path / "baseline"
    session.mkdir()
    scope = ReviewScope.from_dict(subject["reviewScope"])
    replay = capture_replay_context(
        repo_name="ExampleRepo",
        repo_path=repo,
        remote_url=descriptor.remote_url,
        mode="pr",
        source_sha=source,
        base_sha=base,
        source_branch="feature",
        base_branch="main",
        ado_identities=[],
        provider_identities=[pr.repository],
        changed_files=files,
        session_header=header,
        session_dir=session,
        hint_path=None,
        hint_grant_dir=None,
        capture_overlay=False,
        portable_objects=True,
        review_scope=scope,
        target_sha=base,
    )
    trace = {
        "subject": subject,
        "reviewComplete": True,
        "finishedAt": "2026-01-01T00:00:00Z",
        "reviewSettings": {"backendName": "mock"},
        "reviewInputSha": review_input_sha(payloads),
    }
    for filename, value in {
        "replay-context.json": replay.to_dict(),
        "source-payloads.json": payloads,
        "configuration.json": configuration.identity,
        "trace.json": trace,
    }.items():
        (session / filename).write_text(json.dumps(value), encoding="utf-8")
    saved = load_replay_session(session)
    assert saved.context.provider_identities == (pr.repository,)
    assert saved.context.ado_identities == ()
    restored = restore_replay_session(
        session, settings=WorkspaceSettings(clone_cache_dir=str(tmp_path / "cache"))
    )
    try:
        assert _git(restored.workspace.path, "rev-parse", "HEAD") == source
        assert _git(restored.workspace.path, "cat-file", "-t", base) == "commit"
        assert restored.session.source_payloads == payloads
    finally:
        restored.workspace.cleanup()
    args._review_baseline = load_review_baseline(session, configuration, {"backendName": "mock"})
    (repo / "tracked.txt").write_text("committed\nnew incremental\n", encoding="utf-8")
    _git(repo, "commit", "-am", "delta")
    current = _git(repo, "rev-parse", "HEAD")
    metadata.source_commit_sha = current
    workspace.source_sha = current
    delta, _, _, _, delta_files, _, delta_subject = cli._build_review_context(
        args, descriptor, workspace, pr, metadata
    )
    assert "+new incremental" in delta and "+committed" not in delta
    assert delta_files == ["tracked.txt"]
    assert delta_subject["baseSha"] == base and delta_subject["sourceSha"] == current
    assert delta_subject["reviewScope"]["comparisonBaseSha"] == source
    assert delta_subject["provider"] == "github"
    # Same source compared again produces a true empty interval, not a new CLEAN verdict.
    workspace.source_sha = metadata.source_commit_sha = source
    assert cli._build_review_context(args, descriptor, workspace, pr, metadata)[4] == []
    trace["subject"][tamper[0]] = tamper[1]
    (session / "trace.json").write_text(json.dumps(trace), encoding="utf-8")
    error = (
        "invalid saved PR provider provenance"
        if tamper[0] == "providerRepository"
        else "identity disagree"
    )
    with pytest.raises(ReplayError, match=error):
        load_replay_session(session)


def test_auto_custom_null_legacy_selection_and_target_are_CLI_owned(monkeypatch, tmp_path, subject):
    import roundtable.delivery as delivery
    import roundtable.graph as graph

    (tmp_path / "trace.json").write_text(json.dumps({"subject": subject}), encoding="utf-8")
    target = cli._publication_target(str(tmp_path), None)
    assert target == PublicationTarget("github", PR_URL)
    selected = []
    monkeypatch.setattr(graph, "register_config_plugins", lambda _: None)
    monkeypatch.setattr(
        delivery,
        "get_publisher",
        lambda name: (
            selected.append(name) or (None if name is None else SimpleNamespace(name=name))
        ),
    )
    for name, expected in [("auto", "github"), ("custom", "custom"), (None, None)]:
        config = SimpleNamespace(publisher=name)
        monkeypatch.setattr(graph, "get_configuration", lambda config=config: config)
        outcome = cli._configured_sink("publish", target)
        assert selected[-1] == expected
        assert (outcome.name if outcome else None) == expected
    config = SimpleNamespace(sink="azure_devops")
    monkeypatch.setattr(graph, "get_configuration", lambda: config)
    with pytest.raises(ValueError, match="does not match"):
        cli._configured_sink("publish", target)
    assert cli._configured_sink("publish").name == "azure_devops"


@pytest.mark.parametrize("field", ["publisher", "sink"])
@pytest.mark.parametrize("operation", ["publish", "unpublish"])
def test_explicit_null_is_authoritative_without_saved_PR_or_provider_resolution(
    monkeypatch,
    tmp_path,
    field,
    operation,
):
    monkeypatch.setattr(cli, "_delegate_artifact_operation", lambda *_: None)
    monkeypatch.setattr(cli, "get_configuration", lambda: SimpleNamespace(**{field: None}))
    monkeypatch.setattr("roundtable.graph.get_configuration", cli.get_configuration)
    monkeypatch.setattr("roundtable.graph.register_config_plugins", lambda _: None)
    monkeypatch.setattr(
        cli, "_publication_target", lambda *_: pytest.fail("explicit null needs no PR provenance")
    )
    if operation == "publish":
        assert cli._run_publish_for_session(str(tmp_path), PublishOptions()) == cli.EXIT_BAD_ARGS
    else:
        assert (
            cli._run_unpublish_for_session(str(tmp_path), UnpublishOptions()) == cli.EXIT_BAD_ARGS
        )


def test_equivalent_github_override_retains_saved_canonical_target(tmp_path, subject):
    (tmp_path / "trace.json").write_text(json.dumps({"subject": subject}), encoding="utf-8")
    assert cli._publication_target(
        str(tmp_path), "https://github.com/CONTOSO/examplerepo/pull/7"
    ) == PublicationTarget("github", PR_URL)


@pytest.fixture
def ado_dispatch_session(tmp_path, monkeypatch, subject):
    from roundtable.delivery import PublishOutcome
    from roundtable.graph import describe_active_configuration

    saved_url = "https://dev.azure.com/o/p/_git/r/pullrequest/42"
    remote = "https://dev.azure.com/o/p/_git/r"
    subject.update(
        provider="azure_devops",
        prUrl=saved_url,
        prId=42,
        remoteUrl=remote,
        providerRepository=cli.identify_repository(remote).to_dict(),
    )
    (tmp_path / "trace.json").write_text(json.dumps({"subject": subject}), encoding="utf-8")
    (tmp_path / "configuration.json").write_text(
        json.dumps(describe_active_configuration()),
        encoding="utf-8",
    )
    requests, resolutions = [], []
    publisher = SimpleNamespace(
        publish=lambda request: requests.append(("publish", request)) or PublishOutcome(True, 0),
        retract=lambda request: requests.append(("unpublish", request)) or PublishOutcome(True, 0),
    )

    def get_publisher(name):
        resolutions.append(name)
        return publisher

    monkeypatch.setattr("roundtable.delivery.get_publisher", get_publisher)
    return tmp_path, requests, resolutions


@pytest.mark.parametrize("operation", ["publish", "unpublish"])
@pytest.mark.parametrize(
    "override",
    [
        "https://dev.azure.com/o/p/_git/r/pullrequest/42",
        "https://dev.azure.com/o/P/_git/R/pullrequest/42",
        "https://dev.azure.com/O/P/_git/R/pullrequest/42",
        "https://o.visualstudio.com/p/_git/r/pullrequest/42",
        "https://o.visualstudio.com/DefaultCollection/P/_git/R/pullrequest/42",
    ],
)
def test_equivalent_ADO_overrides_dispatch_saved_canonical_target(
    ado_dispatch_session,
    operation,
    override,
):
    session, requests, resolutions = ado_dispatch_session
    options = (
        PublishOptions(pr_override=override)
        if operation == "publish"
        else UnpublishOptions(pr_override=override)
    )
    assert getattr(cli, f"_run_{operation}_for_session")(str(session), options) == 0
    assert resolutions == ["azure_devops"]
    assert [(name, request.target, request.options) for name, request in requests] == [
        (
            operation,
            PublicationTarget(
                "azure_devops",
                "https://dev.azure.com/o/p/_git/r/pullrequest/42",
            ),
            options,
        ),
    ]
    assert requests[0][1].session_dir == session


@pytest.mark.parametrize("operation", ["publish", "unpublish"])
@pytest.mark.parametrize(
    "override",
    [
        "https://dev.azure.com/other/p/_git/r/pullrequest/42",
        "https://dev.azure.com/o/other/_git/r/pullrequest/42",
        "https://dev.azure.com/o/p/_git/other/pullrequest/42",
        "https://dev.azure.com/o/p/_git/r/pullrequest/43",
        "https://other.visualstudio.com/p/_git/r/pullrequest/42",
        "https://github.com/o/r/pull/42",
    ],
)
def test_different_ADO_override_is_blocked_before_publish_or_retract_dispatch(
    ado_dispatch_session,
    operation,
    override,
    capsys,
):
    session, requests, resolutions = ado_dispatch_session
    options = (
        PublishOptions(pr_override=override)
        if operation == "publish"
        else UnpublishOptions(pr_override=override)
    )
    assert getattr(cli, f"_run_{operation}_for_session")(str(session), options) == cli.EXIT_BAD_ARGS
    assert "override targets a different repository or pull request" in capsys.readouterr().err
    assert requests == [] and resolutions == []


def test_github_adoption_retry_is_explicitly_unsupported(tmp_path, subject, monkeypatch, capsys):
    (tmp_path / "trace.json").write_text(json.dumps({"subject": subject}), encoding="utf-8")
    monkeypatch.setattr("roundtable.ado.retry_record", lambda _: pytest.fail("ADO-only write"))
    assert cli._cmd_adoption_retry(argparse.Namespace(session=str(tmp_path))) == cli.EXIT_ERROR
    assert "GitHub adoption recording is not supported" in capsys.readouterr().err


def test_auto_standalone_publish_and_retract_forward_canonical_target(
    monkeypatch, tmp_path, subject
):
    from roundtable.delivery import PublishOutcome

    (tmp_path / "trace.json").write_text(json.dumps({"subject": subject}), encoding="utf-8")
    monkeypatch.setattr(cli, "_delegate_artifact_operation", lambda *_: None)
    requests = []
    publisher = SimpleNamespace(
        publish=lambda request: requests.append(request) or PublishOutcome(True, 0),
        retract=lambda request: requests.append(request) or PublishOutcome(True, 0),
    )
    monkeypatch.setattr(cli, "_configured_sink", lambda command, target: publisher)
    assert cli._run_publish_for_session(str(tmp_path), PublishOptions()) == 0
    assert cli._run_unpublish_for_session(str(tmp_path), UnpublishOptions()) == 0
    assert all(request.target == PublicationTarget("github", PR_URL) for request in requests)


@pytest.mark.parametrize(
    "override",
    ["https://github.com/contoso/ExampleRepo/pull/8", "https://github.com/other/repo/pull/7"],
)
def test_CLI_override_mismatch_fails_before_dispatch(monkeypatch, tmp_path, subject, override):
    (tmp_path / "trace.json").write_text(json.dumps({"subject": subject}), encoding="utf-8")
    with pytest.raises(ValueError, match="different repository or pull request"):
        cli._publication_target(str(tmp_path), override)


def test_local_branch_to_github_is_explicitly_unsupported(tmp_path):
    with pytest.raises(ValueError, match="local branches are unsupported"):
        cli._publication_target(str(tmp_path), PR_URL)
