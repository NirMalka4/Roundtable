"""Tests for git_context: the unified diff gatherer (real temp git repos)."""

from __future__ import annotations

from pathlib import Path

import pytest
from _gitrepo import GitRepo, _git, _init_repo, _write

from roundtable.inputs.git_context import (
    ContextMetadata,
    GitCaptureError,
    ReviewContextOptions,
    determine_base_branch,
    extract_changed_files,
    gather_review_context,
    resolve_default_base_branch,
    resolve_target_ref,
)


# ── gather_review_context (happy path) ──────────────────────────────────────
def test_gather_header_and_sections(feature_repo: GitRepo):
    res = gather_review_context(
        ReviewContextOptions(
            worktree_path=str(feature_repo.path),
            repo_name="TestRepo",
            target_branch="main",
            source_branch="feature",
        )
    )
    assert res.git_context.startswith("=== Repository: TestRepo | Base: main | HEAD: feature ===")
    assert "-- Changed Files --" in res.git_context
    assert "-- Diff --" in res.git_context
    assert "diff --git" in res.git_context


def test_gather_changed_files_rename_aware(feature_repo: GitRepo):
    res = gather_review_context(
        ReviewContextOptions(
            worktree_path=str(feature_repo.path),
            repo_name="TestRepo",
            target_branch="main",
            source_branch="feature",
        )
    )
    assert "calc.py" in res.changed_files
    assert "util/new_helper.py" in res.changed_files
    assert "README.md" not in res.changed_files


def test_gather_metadata_sha_pinning(feature_repo: GitRepo):
    res = gather_review_context(
        ReviewContextOptions(
            worktree_path=str(feature_repo.path),
            repo_name="TestRepo",
            target_branch="main",
            source_branch="feature",
        )
    )
    md = res.metadata
    assert md.snapshot_sha == feature_repo.head_sha
    # merge-base(main, HEAD) == the base commit on main.
    assert md.base_sha == feature_repo.base_sha
    assert md.target_sha == feature_repo.base_sha
    assert md.comparison == "three-dot"
    assert md.diff_command == f"git diff -M {feature_repo.base_sha}...{feature_repo.head_sha}"
    assert md.changed_file_count == 2
    assert md.diff_line_count > 0
    assert md.mode == "managed-snapshot"


def test_gather_history_present(feature_repo: GitRepo):
    res = gather_review_context(
        ReviewContextOptions(
            worktree_path=str(feature_repo.path),
            repo_name="TestRepo",
            target_branch="main",
            source_branch="feature",
        )
    )
    assert "=== Repository: TestRepo ===" in res.git_history
    assert "calc.py" in res.git_history


def test_gather_empty_diff(tmp_path: Path):
    repo = tmp_path / "Empty"
    _init_repo(repo)
    _write(repo, "a.txt", "hello\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    _git(repo, "checkout", "-b", "feature")  # no changes vs main

    res = gather_review_context(
        ReviewContextOptions(
            worktree_path=str(repo),
            repo_name="Empty",
            target_branch="main",
            source_branch="feature",
        )
    )
    assert res.git_context == "No changes detected."
    assert res.changed_files == []
    assert res.metadata.changed_file_count == 0
    head = _git(repo, "rev-parse", "HEAD").strip()
    assert res.git_history == ""
    assert res.metadata.diff_line_count == 0
    assert res.metadata.snapshot_sha == res.metadata.target_sha == res.metadata.base_sha == head
    assert res.metadata.comparison == "three-dot"
    assert res.metadata.diff_command == f"git diff -M {head}...{head}"


def test_rename_detection_uses_new_path(tmp_path: Path):
    repo = tmp_path / "Rename"
    _init_repo(repo)
    _write(repo, "old_name.py", "x = 1\n" * 20)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    _git(repo, "checkout", "-b", "feature")
    _git(repo, "mv", "old_name.py", "new_name.py")
    _git(repo, "commit", "-m", "rename")

    res = gather_review_context(
        ReviewContextOptions(
            worktree_path=str(repo),
            repo_name="Rename",
            target_branch="main",
            source_branch="feature",
        )
    )
    # -M detects the rename; changed_files uses the b/ (new) side.
    assert "new_name.py" in res.changed_files


def test_gather_invalid_worktree_fails_capture(tmp_path: Path):
    with pytest.raises(GitCaptureError):
        gather_review_context(
            ReviewContextOptions(
                worktree_path=str(tmp_path / "does-not-exist"),
                repo_name="Nope",
                target_branch="main",
                source_branch="feature",
            )
        )


# ── resolve_target_ref ──────────────────────────────────────────────────────
def test_resolve_target_ref_local_branch(feature_repo: GitRepo):
    # No origin remote -> resolves to the bare local branch name.
    assert resolve_target_ref(str(feature_repo.path), "main") == "main"


def test_resolve_target_ref_strips_prefixes(feature_repo: GitRepo):
    assert resolve_target_ref(str(feature_repo.path), "refs/heads/main") == "main"
    assert resolve_target_ref(str(feature_repo.path), "origin/main") == "main"


def test_resolve_target_ref_unknown_raises(feature_repo: GitRepo):
    with pytest.raises(ValueError, match="not found"):
        resolve_target_ref(str(feature_repo.path), "no-such-branch")


# ── determine_base_branch ───────────────────────────────────────────────────
def test_determine_base_branch_default(feature_repo: GitRepo):
    # No remote configured -> falls through to the origin/main default.
    assert determine_base_branch(str(feature_repo.path)) == "origin/main"


# ── resolve_default_base_branch (the detection SoT) ─────────────────────────
def test_resolve_default_base_local_main(feature_repo: GitRepo):
    # Local `main` (no origin) is probed as a bare ref and returned bare.
    assert resolve_default_base_branch(str(feature_repo.path)) == "main"


def test_resolve_default_base_local_master(tmp_path: Path):
    repo = tmp_path / "master-repo"
    repo.mkdir()
    _git(repo, "init", "-b", "master")
    _git(repo, "config", "user.email", "t@t")
    _git(repo, "config", "user.name", "t")
    _write(repo, "README.md", "hello\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "initial")
    # No origin/HEAD, no `main` -> falls to the `master` candidate (bare local).
    assert resolve_default_base_branch(str(repo)) == "master"


def test_resolve_default_base_prefers_origin_head(tmp_path: Path):
    origin = tmp_path / "origin-repo"
    origin.mkdir()
    _git(origin, "init", "-b", "develop")
    _git(origin, "config", "user.email", "t@t")
    _git(origin, "config", "user.name", "t")
    _write(origin, "README.md", "hello\n")
    _git(origin, "add", "-A")
    _git(origin, "commit", "-m", "initial")
    clone = tmp_path / "clone-repo"
    _git(tmp_path, "clone", str(origin), str(clone))
    # A fresh clone sets refs/remotes/origin/HEAD -> origin/develop.
    assert resolve_default_base_branch(str(clone)) == "develop"


def test_resolve_default_base_none_when_no_candidate(feature_repo: GitRepo):
    # Restrict candidates to names that do not exist -> undetectable.
    assert (
        resolve_default_base_branch(str(feature_repo.path), candidate_names=("nonexistent",))
        is None
    )


def test_resolve_default_base_honours_custom_candidates(feature_repo: GitRepo):
    # `feature` is the HEAD branch; it must be probeable via a custom list.
    assert (
        resolve_default_base_branch(str(feature_repo.path), candidate_names=("feature",))
        == "feature"
    )


# ── extract_changed_files (pure, b/ side) ───────────────────────────────────
def test_extract_changed_files_b_side_and_dedup():
    diff = (
        "diff --git a/old.py b/renamed.py\n"
        "similarity index 100%\n"
        "diff --git a/x.py b/x.py\n"
        "index 1..2 100644\n"
        "diff --git a/x.py b/x.py\n"  # duplicate
    )
    assert extract_changed_files(diff) == ["renamed.py", "x.py"]


# ── source_sha / mode overrides (the --pr / URL workspace path) ─────────────
def _two_commit_feature(tmp_path: Path) -> tuple[Path, str, str]:
    """A repo whose ``feature`` HEAD has two commits over ``main``.

    Returns (repo, first_sha, head_sha). ``first_sha`` touches only ``a.py``;
    the head commit additionally touches ``b.py``.
    """
    repo = tmp_path / "TwoCommit"
    _init_repo(repo)
    _write(repo, "a.py", "x = 0\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "base")
    _git(repo, "checkout", "-b", "feature")
    _write(repo, "a.py", "x = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "first")
    first_sha = _git(repo, "rev-parse", "HEAD").strip()
    _write(repo, "b.py", "y = 2\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "second")
    head_sha = _git(repo, "rev-parse", "HEAD").strip()
    return repo, first_sha, head_sha


def test_source_sha_anchors_diff_not_head(tmp_path: Path):
    repo, first_sha, _head_sha = _two_commit_feature(tmp_path)
    res = gather_review_context(
        ReviewContextOptions(
            worktree_path=str(repo),
            repo_name="TwoCommit",
            target_branch="main",
            source_branch="feature",
            source_sha=first_sha,
        )
    )
    # Diff is pinned to first_sha: only a.py changed, b.py (head-only) is absent.
    assert res.changed_files == ["a.py"]
    assert res.metadata.snapshot_sha == first_sha
    base = _git(repo, "rev-parse", "main").strip()
    assert res.metadata.diff_command == f"git diff -M {base}...{first_sha}"
    expected_history = _git(repo, "log", "--oneline", "-10", first_sha, "--", "a.py").strip()
    assert res.git_history == f"\n=== Repository: TwoCommit ===\n\n--- a.py ---\n{expected_history}"


def test_absent_source_sha_defaults_to_head(tmp_path: Path):
    repo, _first_sha, head_sha = _two_commit_feature(tmp_path)
    res = gather_review_context(
        ReviewContextOptions(
            worktree_path=str(repo),
            repo_name="TwoCommit",
            target_branch="main",
            source_branch="feature",
        )
    )
    assert set(res.changed_files) == {"a.py", "b.py"}
    assert res.metadata.snapshot_sha == head_sha
    base = _git(repo, "rev-parse", "main").strip()
    assert res.metadata.diff_command == f"git diff -M {base}...{head_sha}"


def test_explicit_mode_is_honored(tmp_path: Path):
    repo, first_sha, _head = _two_commit_feature(tmp_path)
    res = gather_review_context(
        ReviewContextOptions(
            worktree_path=str(repo),
            repo_name="TwoCommit",
            target_branch="main",
            source_branch="feature",
            source_sha=first_sha,
            mode="managed-snapshot",
        )
    )
    # The workspace resolver's authoritative mode is threaded straight through.
    assert res.metadata.mode == "managed-snapshot"


def _options(repo: Path, **kwargs) -> ReviewContextOptions:
    return ReviewContextOptions(
        worktree_path=str(repo),
        repo_name="TestRepo",
        target_branch=kwargs.pop("target_branch", "main"),
        source_branch="feature",
        **kwargs,
    )


@pytest.mark.parametrize("tracking_ref", ["stale", "absent"])
def test_explicit_target_ignores_target_tracking_ref(tmp_path: Path, tracking_ref: str):
    repo, first, head = _two_commit_feature(tmp_path)
    if tracking_ref == "stale":
        _git(
            repo,
            "update-ref",
            "refs/remotes/origin/master",
            _git(repo, "rev-parse", "main").strip(),
        )
    result = gather_review_context(
        _options(repo, target_branch="origin/master", target_sha=first, source_sha=head)
    )
    expected_diff = _git(repo, "diff", "-M", f"{first}...{head}").strip()
    assert result.changed_files == ["b.py"]
    assert result.git_context == (
        "=== Repository: TestRepo | Base: origin/master | HEAD: feature ===\n"
        f"-- Changed Files --\nb.py\n\n-- Diff --\n{expected_diff}"
    )
    assert result.metadata.target_sha == result.metadata.base_sha == first
    assert result.metadata.snapshot_sha == head
    assert result.metadata.diff_command == f"git diff -M {first}...{head}"


def test_local_refs_are_resolved_once_before_git_commands(feature_repo: GitRepo, monkeypatch):
    from roundtable.inputs import git_context

    real_run = git_context.run_git
    calls = []

    def move_refs_after_resolution(args, cwd, **kwargs):
        calls.append(args)
        result = real_run(args, cwd, **kwargs)
        if args[0] == "rev-parse" and args[-1] == "main^{commit}":
            feature_repo.git("update-ref", "refs/heads/main", feature_repo.head_sha)
        if args[0] == "rev-parse" and args[-1] == "HEAD^{commit}":
            feature_repo.git("update-ref", "refs/heads/feature", feature_repo.base_sha)
        return result

    monkeypatch.setattr(git_context, "run_git", move_refs_after_resolution)
    result = gather_review_context(_options(feature_repo.path))
    assert result.changed_files == ["calc.py", "util/new_helper.py"]
    assert result.metadata.snapshot_sha == feature_repo.head_sha
    assert result.metadata.target_sha == result.metadata.base_sha == feature_repo.base_sha
    assert result.metadata.diff_command == (
        f"git diff -M {feature_repo.base_sha}...{feature_repo.head_sha}"
    )
    assert [args for args in calls if args[0] == "merge-base"] == [
        ["merge-base", "--all", feature_repo.base_sha, feature_repo.head_sha]
    ]
    assert [args for args in calls if args[0] == "log"] == [
        ["log", "--oneline", "-10", feature_repo.head_sha, "--", file]
        for file in result.changed_files
    ]
    histories = [
        f"\n--- {file} ---\n"
        + feature_repo.git("log", "--oneline", "-10", feature_repo.head_sha, "--", file).strip()
        for file in result.changed_files
    ]
    assert result.git_history == "\n=== Repository: TestRepo ===\n" + "\n".join(histories)


def test_divergent_full_diff_uses_unique_merge_base(feature_repo: GitRepo):
    repo = feature_repo.path
    feature_repo.git("checkout", "main")
    _write(repo, "target-only.txt", "target-side change\n")
    feature_repo.git("add", "-A")
    feature_repo.git("commit", "-m", "target advances independently")
    target = feature_repo.git("rev-parse", "HEAD").strip()

    result = gather_review_context(
        _options(repo, target_sha=target, source_sha=feature_repo.head_sha)
    )
    assert result.changed_files == ["calc.py", "util/new_helper.py"]
    assert result.metadata.target_sha == target
    assert result.metadata.base_sha == feature_repo.base_sha
    assert result.metadata.comparison == "three-dot"
    assert result.metadata.diff_command == f"git diff -M {target}...{feature_repo.head_sha}"
    assert (
        result.git_context.split("-- Diff --\n", 1)[1]
        == feature_repo.git("diff", "-M", f"{target}...{feature_repo.head_sha}").strip()
    )


def test_two_dot_compares_previous_source_tree(tmp_path: Path):
    repo, first, head = _two_commit_feature(tmp_path)
    result = gather_review_context(
        _options(
            repo,
            target_branch="unavailable-label",
            target_sha=first,
            source_sha=head,
            comparison="two-dot",
        )
    )
    assert result.changed_files == ["b.py"]
    assert result.metadata.base_sha == result.metadata.target_sha == first
    assert result.metadata.snapshot_sha == head
    assert result.metadata.comparison == "two-dot"
    assert result.metadata.diff_command == f"git diff -M {first}..{head}"
    assert (
        result.git_context.split("-- Diff --\n", 1)[1]
        == _git(repo, "diff", "-M", f"{first}..{head}").strip()
    )


def test_two_dot_empty_diff_still_records_interval(feature_repo: GitRepo):
    head = feature_repo.head_sha
    result = gather_review_context(
        _options(feature_repo.path, target_sha=head, source_sha=head, comparison="two-dot")
    )
    assert result.git_context == "No changes detected."
    assert result.changed_files == []
    assert result.git_history == ""
    assert (
        result.metadata.base_sha
        == result.metadata.target_sha
        == result.metadata.snapshot_sha
        == head
    )
    assert result.metadata.comparison == "two-dot"
    assert result.metadata.diff_command == f"git diff -M {head}..{head}"
    assert result.metadata.changed_file_count == result.metadata.diff_line_count == 0


def test_local_abbreviated_target_resolves_to_full_commit(feature_repo: GitRepo):
    result = gather_review_context(
        _options(feature_repo.path, target_branch=feature_repo.base_sha[:10])
    )
    assert result.metadata.target_sha == feature_repo.base_sha
    assert result.metadata.diff_command == (
        f"git diff -M {feature_repo.base_sha}...{feature_repo.head_sha}"
    )
    assert result.changed_files == ["calc.py", "util/new_helper.py"]


@pytest.mark.parametrize("operand", ["source_sha", "target_sha"])
@pytest.mark.parametrize("invalid", ["", "HEAD", "abc1234", "g" * 40, "A" * 40, "a" * 41])
def test_supplied_ids_require_full_commit_ids(feature_repo: GitRepo, operand: str, invalid: str):
    with pytest.raises(GitCaptureError):
        gather_review_context(_options(feature_repo.path, **{operand: invalid}))


@pytest.mark.parametrize("operand", ["source_sha", "target_sha"])
@pytest.mark.parametrize("object_kind", ["missing", "tree", "blob", "tag"])
def test_supplied_id_must_exist_as_a_commit(feature_repo: GitRepo, operand: str, object_kind: str):
    if object_kind == "missing":
        sha = "0" * 40
    elif object_kind == "tree":
        sha = feature_repo.git("rev-parse", "HEAD^{tree}").strip()
    elif object_kind == "blob":
        sha = feature_repo.git("rev-parse", "HEAD:calc.py").strip()
    else:
        feature_repo.git("tag", "-a", "annotated", "-m", "a tag is not a commit")
        sha = feature_repo.git("rev-parse", "annotated").strip()
    with pytest.raises(GitCaptureError):
        gather_review_context(_options(feature_repo.path, **{operand: sha}))


def test_full_rejects_no_merge_base_but_two_dot_compares_trees(feature_repo: GitRepo):
    tree = feature_repo.git("rev-parse", f"{feature_repo.base_sha}^{{tree}}").strip()
    unrelated = feature_repo.git("commit-tree", tree, "-m", "unrelated root").strip()
    opts = _options(feature_repo.path, target_sha=unrelated, source_sha=feature_repo.head_sha)
    with pytest.raises(GitCaptureError):
        gather_review_context(opts)
    opts.comparison = "two-dot"
    result = gather_review_context(opts)
    assert result.changed_files == ["calc.py", "util/new_helper.py"]
    assert result.metadata.base_sha == unrelated
    assert result.metadata.diff_command == f"git diff -M {unrelated}..{feature_repo.head_sha}"
    assert (
        result.git_context.split("-- Diff --\n", 1)[1]
        == feature_repo.git("diff", "-M", f"{unrelated}..{feature_repo.head_sha}").strip()
    )


def test_full_rejects_multiple_merge_bases(feature_repo: GitRepo):
    tree = feature_repo.git("rev-parse", "HEAD^{tree}").strip()
    left = feature_repo.git("commit-tree", tree, "-p", feature_repo.base_sha, "-m", "left").strip()
    right = feature_repo.git(
        "commit-tree", tree, "-p", feature_repo.base_sha, "-m", "right"
    ).strip()
    source = feature_repo.git("commit-tree", tree, "-p", left, "-p", right, "-m", "source").strip()
    target = feature_repo.git("commit-tree", tree, "-p", right, "-p", left, "-m", "target").strip()
    assert set(feature_repo.git("merge-base", "--all", target, source).splitlines()) == {
        left,
        right,
    }
    with pytest.raises(GitCaptureError):
        gather_review_context(_options(feature_repo.path, target_sha=target, source_sha=source))


@pytest.mark.parametrize(
    "kwargs",
    [
        {"comparison": "invalid"},
        {"comparison": "two-dot"},
    ],
)
def test_comparison_contract_is_enforced(feature_repo: GitRepo, kwargs):
    with pytest.raises(GitCaptureError):
        gather_review_context(_options(feature_repo.path, **kwargs))


@pytest.mark.parametrize("command", ["diff", "log", "merge-base"])
def test_failed_required_capture_does_not_become_context(
    feature_repo: GitRepo, monkeypatch, command
):
    from roundtable.inputs import git_context
    from roundtable.inputs._gitexec import GitError, GitResult

    real_run = git_context.run_git

    def fail_capture(args, cwd, **kwargs):
        if args[0] == command:
            if not kwargs.get("check", True):
                return GitResult("", "injected capture failure", 128)
            raise GitError(args, 128, "injected capture failure")
        return real_run(args, cwd, **kwargs)

    monkeypatch.setattr(git_context, "run_git", fail_capture)
    with pytest.raises(GitCaptureError):
        gather_review_context(_options(feature_repo.path))


def test_diff_overflow_fails_capture_instead_of_truncating(feature_repo: GitRepo, monkeypatch):
    from roundtable.inputs import _gitexec

    monkeypatch.setattr(_gitexec, "MAX_BUFFER", 100)
    with pytest.raises(GitCaptureError):
        gather_review_context(_options(feature_repo.path))


def test_dirty_working_tree_does_not_change_committed_diff(feature_repo: GitRepo):
    before = gather_review_context(_options(feature_repo.path))
    _write(feature_repo.path, "calc.py", "uncommitted replacement\n")
    _write(feature_repo.path, "untracked.py", "untracked\n")
    after = gather_review_context(_options(feature_repo.path))
    assert after.git_context == before.git_context
    assert after.git_history == before.git_history
    assert after.changed_files == before.changed_files
    assert after.metadata.snapshot_sha == before.metadata.snapshot_sha
    status = {
        entry[3:]: entry[:2]
        for entry in feature_repo.git("status", "--porcelain=v1", "-z").split("\0")
        if entry
    }
    assert status == {"calc.py": " M", "untracked.py": "??"}
    assert (feature_repo.path / "untracked.py").read_text(encoding="utf-8") == "untracked\n"


def test_metadata_old_positional_constructor_remains_compatible():
    metadata = ContextMetadata(
        "a" * 40, "main", "feature", "managed", "time", "path", 0, 0, "managed-snapshot", None
    )
    assert metadata.target_sha is None
    assert metadata.comparison == "three-dot"


def test_resolved_ids_are_validated_before_diff(feature_repo: GitRepo, monkeypatch):
    from roundtable.inputs import git_context
    from roundtable.inputs._gitexec import GitResult

    def invalid_resolution(args, cwd, **kwargs):
        assert args[0] == "rev-parse", "invalid resolved IDs must not reach diff/history"
        return GitResult("abc1234\n", "", 0)

    monkeypatch.setattr(git_context, "run_git", invalid_resolution)
    with pytest.raises(GitCaptureError):
        gather_review_context(_options(feature_repo.path))
