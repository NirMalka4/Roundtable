from __future__ import annotations

import json
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID

import pytest

from roundtable import cli
from roundtable.bundle import resolve_bundle
from roundtable.graph import Configuration, get_configuration
from roundtable.inputs import (
    IncrementalReviewError,
    capture_replay_context,
    load_replay_session,
    load_review_baseline,
    validate_review_interval,
)
from roundtable.review import make_session_id
from roundtable.settings import relative_artifact_path, resolve_artifact_path
from roundtable.types import REVIEW_SCOPE_KEY, ReviewScope, opaque_run_id, review_input_sha

REMOTE = "https://dev.azure.com/contoso/ExampleProject/_git/ExampleRepo"
REPOSITORY_IDENTITY = "provider-cache-key"
SETTINGS = {"backendName": "mock"}


def git(repo: Path, *args: str) -> str:
    return (
        subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True)
        .stdout.decode("utf-8", "replace")
        .strip()
    )


def commit(repo: Path, files: dict[str, str]) -> str:
    for name, content in files.items():
        (repo / name).write_text(content, encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "synthetic change")
    return git(repo, "rev-parse", "HEAD")


def expected_corpus(repo: Path, interval: str) -> tuple[list[str], str]:
    files = git(repo, "diff", "-M", "--name-only", interval).splitlines()
    diff = git(repo, "diff", "-M", interval)
    return files, (
        "=== Repository: ExampleRepo | Base: main | HEAD: feature ===\n"
        f"-- Changed Files --\n{chr(10).join(files)}\n\n-- Diff --\n{diff}"
    )


@pytest.fixture
def scenario(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "remote", "add", "origin", REMOTE)
    c1 = commit(repo, {"shared.txt": "base\n"})
    git(repo, "checkout", "-qb", "feature")
    c2 = commit(repo, {"shared.txt": "base\nearlier\n", "earlier.txt": "earlier\n"})
    workspace = SimpleNamespace(
        path=repo,
        mode="managed-snapshot",
        source_sha=c2,
        base_sha=c1,
        target=SimpleNamespace(
            repository=SimpleNamespace(cache_key=REPOSITORY_IDENTITY),
            revision=SimpleNamespace(base_label="main"),
            acquisition=SimpleNamespace(
                provenance=SimpleNamespace(value="provider_verified_remote")
            ),
        ),
    )
    descriptor = SimpleNamespace(name="ExampleRepo", branch="feature", remote_url=REMOTE)
    metadata = SimpleNamespace(
        target_commit_sha=c1,
        source_commit_sha=c2,
        target_branch="main",
        source_branch="feature",
        title="Synthetic PR",
        description="",
    )
    args = SimpleNamespace(pr=f"{REMOTE}/pullrequest/42", base_branch=None)
    monkeypatch.setattr(cli, "resolve_ado_identities", lambda **kwargs: [])
    config = get_configuration(resolve_bundle("buddies"))
    captured = cli._build_review_context(
        args, descriptor, workspace, metadata=metadata, pr=SimpleNamespace(pr_id=42)
    )
    context, header, _, payloads, files, _, subject = captured
    session = tmp_path / "R1"
    session.mkdir()
    replay = capture_replay_context(
        repo_name=descriptor.name,
        repo_path=repo,
        remote_url=REMOTE,
        mode="pr",
        source_sha=c2,
        base_sha=c1,
        source_branch="feature",
        base_branch="main",
        ado_identities=[],
        changed_files=files,
        session_header=header,
        session_dir=session,
        hint_path=None,
        hint_grant_dir=None,
        capture_overlay=False,
        review_scope=ReviewScope.from_dict(subject[REVIEW_SCOPE_KEY]),
        target_sha=c1,
    )
    trace = {
        "subject": subject,
        "reviewComplete": True,
        "reviewSettings": SETTINGS,
        "verdict": "REJECT",
        "finishedAt": "2026-01-01T00:00:00.000000Z",
        "reviewInputSha": review_input_sha(payloads),
    }
    for name, value in {
        "replay-context.json": replay.to_dict(),
        "source-payloads.json": payloads,
        "configuration.json": config.identity,
        "trace.json": trace,
    }.items():
        (session / name).write_text(json.dumps(value), encoding="utf-8")
    return SimpleNamespace(
        repo=repo,
        c1=c1,
        c2=c2,
        workspace=workspace,
        descriptor=descriptor,
        metadata=metadata,
        args=args,
        config=config,
        session=session,
        trace=trace,
        context=context,
    )


def test_follow_up_corpus_excludes_unchanged_earlier_work(scenario):
    s = scenario
    c3 = commit(s.repo, {"shared.txt": "base\nearlier\nfresh\n", "fresh.txt": "fresh\n"})
    s.metadata.source_commit_sha = c3
    s.workspace.source_sha = c3
    s.args._review_baseline = load_review_baseline(s.session, s.config, SETTINGS)
    context, _, _, payloads, files, _, subject = cli._build_review_context(
        s.args, s.descriptor, s.workspace, metadata=s.metadata, pr=SimpleNamespace(pr_id=42)
    )
    assert set(files) == {"shared.txt", "fresh.txt"}
    expected_files, expected_context = expected_corpus(s.repo, f"{s.c2}..{c3}")
    assert files == expected_files
    assert context == expected_context
    assert payloads["ReviewDiff"] == context
    assert subject["baseSha"] == s.c1
    assert subject["sourceSha"] == c3
    scope = ReviewScope.from_dict(subject[REVIEW_SCOPE_KEY])
    assert scope.diff_range(c3) == f"{s.c2}..{c3}"
    assert scope.parent_run_id == opaque_run_id("R1")
    assert set(subject["prChangedFiles"]) == {"shared.txt", "fresh.txt", "earlier.txt"}
    record = cli._git_context(
        s.workspace, add_dirs=[], cwd=str(s.repo), changed_files=files, subject=subject
    )
    assert record["baseSha"] == s.c1
    assert record["reviewScope"] == scope.to_dict()
    assert record["diffCommand"] == f"git diff -M {s.c2}..{c3}"


@pytest.mark.parametrize("mode", ["pr", "branch"])
def test_cli_mock_runs_persist_real_full_then_incremental_corpora(scenario, monkeypatch, mode):
    s = scenario
    artifacts = s.session.parent / "actual-artifacts"
    results = []
    from roundtable.context import enrichers

    target_sha = s.c1
    if mode == "branch":
        git(s.repo, "checkout", "-q", "main")
        target_sha = commit(s.repo, {"mainline.txt": "already on target\n"})
        git(s.repo, "checkout", "-q", "feature")
        git(s.repo, "remote", "remove", "origin")
        s.descriptor.remote_url = None
        s.workspace.base_sha = target_sha

    root = s.session.parent / "mock-input-bundle"
    root.mkdir()
    (root / "review.md").write_text(
        "---\ndescription: Review the selected interval.\n---\nReview the provided change interval.",
        encoding="utf-8",
    )
    document = {
        "name": "incremental-input-fixture",
        "publisher": None,
        "domain_values": {
            "values": {"severity": ["HIGH"], "verdict": ["APPROVE", "REJECT", "UNKNOWN"]}
        },
        "agents": [
            {"key": "ReviewDiff", "emoji": "", "kind": "source"},
            {"key": "GitHistory", "emoji": "", "kind": "source"},
            {
                "key": "Reviewer",
                "emoji": "",
                "kind": "llm",
                "model": "mock",
                "system_prompt": {"instructions": "review.md"},
                "edges": [{"from": "ReviewDiff"}, {"from": "GitHistory", "required": False}],
            },
            {
                "key": "Verdict",
                "emoji": "",
                "kind": "code",
                "code_fn": "test_incremental_verdict",
                "edges": [{"from": "Reviewer"}],
            },
        ],
    }
    (root / "agent_graph.yaml").write_text(json.dumps(document), encoding="utf-8")
    s.config = Configuration.from_document(document, root=root)
    monkeypatch.setitem(
        enrichers._REGISTRY,
        "test_incremental_verdict",
        lambda *_args: json.dumps(
            {
                "verdict": "REJECT",
                "counts": {"blocking": 1, "nonBlocking": 0, "all": 1, "security": 0},
            }
        ),
    )
    monkeypatch.setattr(cli, "get_configuration", lambda: s.config)
    monkeypatch.setattr(cli, "bundle_root", lambda: s.config.root)
    monkeypatch.setattr(cli, "_preflight_graph", lambda configuration: None)
    monkeypatch.setattr(cli, "load_mcp_needs_map", lambda *args: {})
    s.workspace.cleanup = lambda: None

    def resolve_target(args, root):
        return cli._ReviewTarget(
            s.workspace,
            s.descriptor,
            SimpleNamespace(pr_id=42) if mode == "pr" else None,
            s.metadata if mode == "pr" else None,
            f"synthetic-{mode}",
            artifacts,
            make_session_id(f"{mode}-feature"),
        )

    monkeypatch.setattr(cli, "_resolve_review_target", resolve_target)

    def args(since=None):
        values = [
            "review",
            "--backend",
            "mock",
            "--artifacts-dir",
            str(artifacts),
            "--no-dump-prompts",
        ]
        if mode == "pr":
            values.extend(["--pr", s.args.pr])
        else:
            values.extend([str(s.repo), "--base-branch", "main"])
        if since:
            values.extend(["--since-review", str(since)])
        parsed = cli.build_parser().parse_args(values)
        parsed._result_callback = results.append
        return parsed

    assert cli._cmd_review(args()) in (0, 1)
    assert len(results) == 1
    r1 = results[0].persist.session_dir
    trace1 = json.loads((r1 / "trace.json").read_text(encoding="utf-8"))
    assert trace1["reviewComplete"] is True
    assert trace1["subject"]["reviewScope"]["kind"] == "full"
    assert trace1["subject"]["mode"] == mode
    assert trace1["subject"]["targetSha"] == target_sha
    assert trace1["subject"]["baseSha"] == s.c1
    full_files, full_context = expected_corpus(s.repo, f"{target_sha}...{s.c2}")
    full_saved = load_replay_session(r1)
    assert full_saved.context.changed_files == tuple(full_files)
    assert full_saved.source_payloads["ReviewDiff"] == full_context
    assert (
        next(a for a in trace1["agents"] if a["agent"] == "ReviewDiff")["response"] == full_context
    )
    c3 = commit(s.repo, {"shared.txt": "base\nearlier\nfresh\n", "fresh.txt": "fresh\n"})
    s.metadata.source_commit_sha = c3
    s.workspace.source_sha = c3
    assert cli._cmd_review(args(r1)) in (0, 1)
    assert len(results) == 2
    r2 = results[1].persist.session_dir
    saved = load_replay_session(r2)
    assert saved.context.review_scope.kind == "incremental"
    assert saved.context.review_scope.comparison_base_sha == s.c2
    diff = saved.source_payloads["ReviewDiff"]
    expected_files, expected_diff = expected_corpus(s.repo, f"{s.c2}..{c3}")
    assert diff == expected_diff
    assert saved.context.changed_files == tuple(expected_files)
    assert saved.context.changed_files == ("fresh.txt", "shared.txt")
    trace2 = json.loads((r2 / "trace.json").read_text(encoding="utf-8"))
    assert trace2["reviewComplete"] is True
    assert next(a for a in trace2["agents"] if a["agent"] == "ReviewDiff")["response"] == diff
    assert trace2["subject"]["baseSha"] == s.c1
    assert trace2["subject"]["targetSha"] == target_sha
    assert trace2["subject"]["sourceSha"] == c3
    assert trace2["subject"]["reviewScope"] == saved.context.review_scope.to_dict()


@pytest.mark.parametrize("change", ["incomplete", "legacy", "settings", "configuration", "scope"])
def test_baseline_refuses_unverified_or_incompatible_saved_runs(scenario, change):
    s = scenario
    if change == "incomplete":
        s.trace["reviewComplete"] = False
    elif change == "legacy":
        del s.trace["subject"][REVIEW_SCOPE_KEY]
    elif change == "settings":
        s.trace["reviewSettings"] = {"backendName": "copilot"}
    elif change == "configuration":
        value = dict(s.config.identity)
        value["graphConfigSha"] = "wrong"
        (s.session / "configuration.json").write_text(json.dumps(value), encoding="utf-8")
    else:
        s.trace["subject"]["diffCommand"] = "git diff origin/main...HEAD"
    (s.session / "trace.json").write_text(json.dumps(s.trace), encoding="utf-8")
    with pytest.raises(IncrementalReviewError):
        load_review_baseline(s.session, s.config, SETTINGS)


@pytest.mark.parametrize("change", ["repo", "pr", "target", "rewrite"])
def test_interval_refuses_target_identity_and_history_drift(scenario, change):
    s = scenario
    baseline = load_review_baseline(s.session, s.config, SETTINGS)
    source = commit(s.repo, {"fresh.txt": "fresh\n"})
    target, repository_identity, pr_id = s.c1, REPOSITORY_IDENTITY, 42
    if change == "repo":
        repository_identity += "-different"
    elif change == "pr":
        pr_id = 43
    elif change == "target":
        target = s.c2
    else:
        git(s.repo, "checkout", "-qb", "rewrite", s.c1)
        source = commit(s.repo, {"fresh.txt": "rewritten\n"})
    with pytest.raises(IncrementalReviewError):
        validate_review_interval(
            baseline,
            repo_path=s.repo,
            repository_identity=repository_identity,
            mode="pr",
            pr_id=pr_id,
            source_branch="feature",
            target_sha=target,
            source_sha=source,
        )


def test_empty_delta_never_runs_agents_or_creates_clean_verdict(scenario, monkeypatch):
    s = scenario
    s.args._review_baseline = load_review_baseline(s.session, s.config, SETTINGS)
    s.args.hint = s.args.hint_path = None
    target = cli._ReviewTarget(
        s.workspace,
        s.descriptor,
        SimpleNamespace(pr_id=42),
        s.metadata,
        "pr",
        s.session.parent / "artifacts",
        "R2",
    )
    monkeypatch.setattr(cli, "run_review", lambda **kwargs: pytest.fail("empty delta ran agents"))
    assert cli._execute_review(s.args, target, SimpleNamespace(), s.config) == 0
    assert not (target.base_dir / "R2").exists()


def test_target_sync_is_refused_even_with_unchanged_target_and_valid_ancestry(scenario):
    s = scenario
    git(s.repo, "checkout", "-q", "main")
    target = commit(s.repo, {"mainline.txt": "already on target\n"})
    git(s.repo, "checkout", "-q", "feature")
    s.metadata.target_commit_sha = target
    _, _, _, _, _, _, subject = cli._build_review_context(
        s.args, s.descriptor, s.workspace, metadata=s.metadata, pr=SimpleNamespace(pr_id=42)
    )
    raw = json.loads((s.session / "replay-context.json").read_text(encoding="utf-8"))
    raw["revision"].update(baseSha=target, targetSha=target)
    raw[REVIEW_SCOPE_KEY] = subject[REVIEW_SCOPE_KEY]
    s.trace["subject"] = subject
    (s.session / "replay-context.json").write_text(json.dumps(raw), encoding="utf-8")
    (s.session / "trace.json").write_text(json.dumps(s.trace), encoding="utf-8")
    baseline = load_review_baseline(s.session, s.config, SETTINGS)
    git(s.repo, "merge", "--no-ff", "-qm", "sync synthetic target", "main")
    source = git(s.repo, "rev-parse", "HEAD")
    git(s.repo, "merge-base", "--is-ancestor", s.c2, source)
    assert git(s.repo, "diff", "--name-only", f"{s.c2}..{source}") == "mainline.txt"
    with pytest.raises(IncrementalReviewError):
        validate_review_interval(
            baseline,
            repo_path=s.repo,
            repository_identity=REPOSITORY_IDENTITY,
            mode="pr",
            pr_id=42,
            source_branch="feature",
            target_sha=target,
            source_sha=source,
        )


def test_completed_incremental_run_is_next_boundary_without_aggregate_verdict(scenario):
    s = scenario
    c3 = commit(s.repo, {"fresh.txt": "fresh\n"})
    s.metadata.source_commit_sha = c3
    s.args._review_baseline = load_review_baseline(s.session, s.config, SETTINGS)
    _, header, _, payloads, files, _, subject = cli._build_review_context(
        s.args, s.descriptor, s.workspace, metadata=s.metadata, pr=SimpleNamespace(pr_id=42)
    )
    scope = ReviewScope.from_dict(subject[REVIEW_SCOPE_KEY])
    trace = dict(s.trace)
    trace["subject"] = subject
    trace["reviewInputSha"] = review_input_sha(payloads)
    replay = json.loads((s.session / "replay-context.json").read_text(encoding="utf-8"))
    replay["revision"]["sourceSha"] = c3
    replay["sessionHeader"] = header
    replay["changedFiles"] = files
    replay[REVIEW_SCOPE_KEY] = scope.to_dict()
    r2 = s.session.parent / "R2"
    r2.mkdir()
    for name, value in {
        "trace.json": trace,
        "replay-context.json": replay,
        "source-payloads.json": payloads,
        "configuration.json": s.config.identity,
    }.items():
        (r2 / name).write_text(json.dumps(value), encoding="utf-8")
    c4 = commit(s.repo, {"next.txt": "next\n"})
    s.metadata.source_commit_sha = c4
    s.args._review_baseline = load_review_baseline(r2, s.config, SETTINGS)
    context, _, _, _, files, _, subject = cli._build_review_context(
        s.args, s.descriptor, s.workspace, metadata=s.metadata, pr=SimpleNamespace(pr_id=42)
    )
    assert files == ["next.txt"]
    expected_files, expected_context = expected_corpus(s.repo, f"{c3}..{c4}")
    assert files == expected_files
    assert context == expected_context
    assert subject[REVIEW_SCOPE_KEY]["comparisonBaseSha"] == c3
    assert subject[REVIEW_SCOPE_KEY]["parentRunId"] == opaque_run_id("R2")


def test_incremental_replay_retains_delta_scope_and_payloads(scenario):
    s = scenario
    c3 = commit(s.repo, {"fresh.txt": "fresh\n"})
    scope = ReviewScope("incremental", s.c2, "two-dot", s.c2, opaque_run_id("R1"))
    context = capture_replay_context(
        repo_name="ExampleRepo",
        repo_path=s.repo,
        remote_url=REMOTE,
        mode="pr",
        source_sha=c3,
        base_sha=s.c1,
        source_branch="feature",
        base_branch="main",
        ado_identities=[],
        changed_files=["fresh.txt"],
        session_header="delta",
        session_dir=s.session,
        hint_path=None,
        hint_grant_dir=None,
        capture_overlay=False,
        review_scope=scope,
        target_sha=s.c1,
    )
    (s.session / "replay-context.json").write_text(json.dumps(context.to_dict()), encoding="utf-8")
    payload = {"ReviewDiff": git(s.repo, "diff", "-M", f"{s.c2}..{c3}")}
    (s.session / "source-payloads.json").write_text(json.dumps(payload), encoding="utf-8")
    trace = dict(s.trace)
    trace["subject"] = {
        **trace["subject"],
        "sourceSha": c3,
        REVIEW_SCOPE_KEY: scope.to_dict(),
        "diffCommand": f"git diff -M {s.c2}..{c3}",
    }
    trace["reviewInputSha"] = review_input_sha(payload)
    (s.session / "trace.json").write_text(json.dumps(trace), encoding="utf-8")
    saved = load_replay_session(s.session)
    assert saved.context.review_scope == scope
    assert saved.source_payloads == payload
    assert saved.context.changed_files == ("fresh.txt",)


def test_run_ids_and_public_aliases_do_not_collide_at_same_clock(tmp_path, monkeypatch):
    from roundtable.review import flow

    now = datetime(2026, 1, 1, tzinfo=UTC)
    unique_ids = (UUID(int=1), UUID(int=2))
    generated = iter(unique_ids)
    monkeypatch.setattr(flow.uuid, "uuid4", lambda: next(generated))
    first, second = (make_session_id("private/feature", now=now) for _ in range(2))
    assert first != second
    monkeypatch.setenv("ROUNDTABLE_ARTIFACTS_DIR", str(tmp_path))
    from roundtable.settings.workspace import reset_settings_cache

    reset_settings_cache()
    try:
        aliases = []
        for name, unique_id in zip((first, second), unique_ids, strict=True):
            session = tmp_path / "ExampleRepo" / name
            session.mkdir(parents=True)
            alias = relative_artifact_path(session)
            assert alias == f"ExampleRepo/session_{now:%Y%m%d%H%M%S}_{unique_id.hex}"
            aliases.append(alias)
            assert resolve_artifact_path(alias) == session
        assert aliases[0] != aliases[1]
    finally:
        reset_settings_cache()
