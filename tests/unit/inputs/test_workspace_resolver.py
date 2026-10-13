"""Invariant tests for the two explicit workspace acquisition modes."""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

from roundtable.inputs.workspace import (
    MODE_MANAGED_SNAPSHOT,
    CloneCache,
    CloneError,
    WorkspaceError,
    WorkspaceRequest,
    has_active_lease,
    resolve_workspace,
)
from roundtable.inputs.workspace import resolver as resolver_module
from roundtable.providers import ProviderId, RepositoryIdentity


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=cwd, capture_output=True, timeout=60)
    if proc.returncode:
        raise RuntimeError(proc.stderr.decode("utf-8", "replace"))
    return proc.stdout.decode("utf-8", "replace")


def _repo(path: Path) -> tuple[str, str]:
    path.mkdir(parents=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "test@example.invalid")
    _git(path, "config", "user.name", "Test")
    _git(path, "config", "commit.gpgsign", "false")
    (path / "f.txt").write_text("base\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-m", "base")
    base = _git(path, "rev-parse", "HEAD").strip()
    (path / "f.txt").write_text("source\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-m", "source")
    return base, _git(path, "rev-parse", "HEAD").strip()


def _cache(tmp_path: Path) -> CloneCache:
    return CloneCache(tmp_path / "managed" / "clones", 100.0, 30.0)


def _local_request(repo: Path, base: str, source: str) -> WorkspaceRequest:
    return WorkspaceRequest(
        mode="local",
        repo_path=str(repo),
        source_sha=source,
        base_sha=base,
        target_ref="main",
    )


def _remote_request(remote: Path, base: str, source: str) -> WorkspaceRequest:
    url = str(remote)
    identity = RepositoryIdentity(
        ProviderId("fake"),
        "fake.example",
        "repo",
        "repo",
        canonical_url=url,
    )
    return WorkspaceRequest(
        mode="remote",
        remote_url=url,
        repository=identity,
        authorization_resolver=lambda _url: None,
        source_sha=source,
        base_sha=base,
    )


@pytest.mark.parametrize("origin", [None, "https://github.com/example/repo.git"])
def test_clean_local_review_is_offline_and_ignores_origin(
    tmp_path: Path, monkeypatch, origin: str | None
) -> None:
    repository = tmp_path / "developer-checkout"
    base, source = _repo(repository)
    if origin:
        _git(repository, "remote", "add", "origin", origin)
    cache = _cache(tmp_path)
    monkeypatch.setattr(
        cache,
        "acquire",
        lambda *_args, **_kwargs: pytest.fail("local mode must not use remote acquisition"),
    )

    workspace = resolve_workspace(_local_request(repository, base, source), cache=cache)
    try:
        assert workspace.mode == MODE_MANAGED_SNAPSHOT
        assert workspace.path != repository
        assert workspace.clone_path is not None
        assert workspace.clone_path != repository
        assert workspace.path.parent == cache.root.parent / "worktrees"
        assert has_active_lease(workspace.clone_path)
        assert _git(workspace.path, "rev-parse", "HEAD").strip() == source
        assert _git(workspace.path, "rev-parse", "--abbrev-ref", "HEAD").strip() == "HEAD"
        assert (workspace.path / "f.txt").read_text(encoding="utf-8") == "source\n"
        assert workspace.target.acquisition.provenance.value == "explicit_local_repository"
        cache.ttl_days = 1.0
        old = time.time() - 3 * 86400
        os.utime(workspace.clone_path, (old, old))
        assert workspace.clone_path not in cache.gc()
    finally:
        snapshot = workspace.path
        owner = workspace.clone_path
        workspace.cleanup()
        workspace.cleanup()
    assert not snapshot.exists()
    assert owner is not None
    assert owner.exists()
    assert not has_active_lease(owner)


@pytest.mark.parametrize("kind", ["staged", "unstaged", "untracked"])
def test_dirty_local_state_is_rejected_before_snapshot(tmp_path: Path, kind: str) -> None:
    repository = tmp_path / "repo"
    base, source = _repo(repository)
    if kind == "staged":
        (repository / "staged.txt").write_text("x", encoding="utf-8")
        _git(repository, "add", "staged.txt")
    elif kind == "unstaged":
        (repository / "f.txt").write_text("dirty\n", encoding="utf-8")
    else:
        (repository / "untracked.txt").write_text("x", encoding="utf-8")

    with pytest.raises(WorkspaceError, match=kind):
        resolve_workspace(_local_request(repository, base, source), cache=_cache(tmp_path))


def test_ignored_files_are_not_visible_in_local_snapshot(tmp_path: Path) -> None:
    repository = tmp_path / "repo"
    base, _source = _repo(repository)
    (repository / ".gitignore").write_text("ignored.tmp\n", encoding="utf-8")
    _git(repository, "add", ".gitignore")
    _git(repository, "commit", "-m", "ignore")
    source = _git(repository, "rev-parse", "HEAD").strip()
    (repository / "ignored.tmp").write_text("ambient", encoding="utf-8")

    workspace = resolve_workspace(_local_request(repository, base, source), cache=_cache(tmp_path))
    try:
        assert not (workspace.path / "ignored.tmp").exists()
    finally:
        workspace.cleanup()


def test_local_snapshot_does_not_inherit_required_smudge_filter(tmp_path: Path) -> None:
    repository = tmp_path / "repo"
    base, _source = _repo(repository)
    payload = b"committed bytes\r\n\x00available offline\n"
    (repository / "filtered.bin").write_bytes(payload)
    _git(repository, "add", "filtered.bin")
    _git(repository, "commit", "-m", "payload")
    (repository / ".gitattributes").write_text(
        "filtered.bin filter=roundtable-sentinel -text\n",
        encoding="utf-8",
    )
    _git(repository, "add", ".gitattributes")
    _git(repository, "commit", "-m", "attributes")
    source = _git(repository, "rev-parse", "HEAD").strip()

    sentinel = tmp_path / "filter-invoked"
    filter_script = tmp_path / "required_smudge.py"
    filter_script.write_text(
        "from pathlib import Path\n"
        "import sys\n"
        "Path(sys.argv[1]).write_text('invoked', encoding='utf-8')\n"
        "sys.stdout.buffer.write(sys.stdin.buffer.read())\n"
        "raise SystemExit(97)\n",
        encoding="utf-8",
    )
    clean_script = tmp_path / "clean_passthrough.py"
    clean_script.write_text(
        "import sys\nsys.stdout.buffer.write(sys.stdin.buffer.read())\n",
        encoding="utf-8",
    )
    command = f'"{sys.executable}" "{filter_script}" "{sentinel}"'
    clean_command = f'"{sys.executable}" "{clean_script}"'
    _git(repository, "config", "filter.roundtable-sentinel.clean", clean_command)
    _git(repository, "config", "filter.roundtable-sentinel.smudge", command)
    _git(repository, "config", "filter.roundtable-sentinel.required", "true")
    source_hooks = tmp_path / "source-hooks"
    source_hooks.mkdir()
    _git(repository, "config", "core.hooksPath", str(source_hooks))
    _git(repository, "remote", "add", "origin", "https://example.invalid/repository")
    assert _git(repository, "status", "--porcelain=v1") == ""

    cache = _cache(tmp_path)
    workspace = resolve_workspace(_local_request(repository, base, source), cache=cache)
    try:
        assert workspace.clone_path is not None
        assert workspace.clone_path != repository
        assert not sentinel.exists()
        assert (workspace.path / "filtered.bin").read_bytes() == payload
        assert _git(workspace.clone_path, "remote") == ""
        local_config = _git(workspace.clone_path, "config", "--local", "--list")
        assert str(repository) not in local_config
        assert "filter.roundtable-sentinel" not in local_config
        assert "core.hookspath" not in local_config.lower()
        assert not (workspace.clone_path / ".git" / "objects" / "info" / "alternates").exists()
        refs = set(_git(workspace.clone_path, "for-each-ref", "--format=%(refname)").splitlines())
        assert refs == {
            f"refs/roundtable/objects/{base}",
            f"refs/roundtable/objects/{source}",
        }
        common = Path(
            _git(workspace.path, "rev-parse", "--path-format=absolute", "--git-common-dir").strip()
        )
        assert common.resolve() == (workspace.clone_path / ".git").resolve()
        configured_filter = subprocess.run(
            ["git", "config", "--local", "--get", "filter.roundtable-sentinel.smudge"],
            cwd=workspace.clone_path,
            capture_output=True,
            timeout=60,
        )
        assert configured_filter.returncode == 1
    finally:
        workspace.cleanup()
    assert not sentinel.exists()


def test_linked_worktree_supplies_its_selected_committed_head(tmp_path: Path) -> None:
    main = tmp_path / "main"
    base, _source = _repo(main)
    linked = tmp_path / "linked"
    _git(main, "worktree", "add", "-b", "feature", str(linked))
    (linked / "linked.txt").write_text("selected\n", encoding="utf-8")
    _git(linked, "add", "linked.txt")
    _git(linked, "commit", "-m", "linked")
    source = _git(linked, "rev-parse", "HEAD").strip()

    workspace = resolve_workspace(_local_request(linked, base, source), cache=_cache(tmp_path))
    try:
        assert _git(workspace.path, "rev-parse", "HEAD").strip() == source
        assert (workspace.path / "linked.txt").read_text(encoding="utf-8") == "selected\n"
    finally:
        workspace.cleanup()


def test_remote_mode_uses_only_the_managed_clone_cache(tmp_path: Path) -> None:
    remote = tmp_path / "remote"
    base, source = _repo(remote)
    ambient = tmp_path / "developer"
    _git(tmp_path, "clone", str(remote), str(ambient))
    (ambient / "ambient.txt").write_text("must not leak", encoding="utf-8")

    workspace = resolve_workspace(
        _remote_request(remote, base, source),
        cache=_cache(tmp_path),
    )
    try:
        assert workspace.clone_path != ambient
        assert not (workspace.path / "ambient.txt").exists()
        assert workspace.target.acquisition.provenance.value == "provider_verified_remote"
    finally:
        workspace.cleanup()


def test_remote_sync_failure_happens_before_worktree_creation(tmp_path: Path, monkeypatch) -> None:
    remote = tmp_path / "remote"
    base, source = _repo(remote)
    cache = _cache(tmp_path)
    monkeypatch.setattr(
        cache,
        "acquire",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(CloneError("sync failed")),
    )
    monkeypatch.setattr(
        resolver_module,
        "add_detached_worktree",
        lambda *_args, **_kwargs: pytest.fail("worktree must not start after sync failure"),
    )

    with pytest.raises(CloneError, match="sync failed"):
        resolve_workspace(_remote_request(remote, base, source), cache=cache)


def test_missing_reachable_object_fails_before_worktree_creation(
    tmp_path: Path,
    monkeypatch,
) -> None:
    remote = tmp_path / "remote"
    base, source = _repo(remote)
    cache = _cache(tmp_path)
    clone = cache.ensure(str(remote), source_sha=source, base_sha=base)
    _git(clone, "config", "user.email", "test@example.invalid")
    _git(clone, "config", "user.name", "Test")
    _git(clone, "config", "commit.gpgsign", "false")
    (clone / "source-only.txt").write_text("missing later\n", encoding="utf-8")
    _git(clone, "add", "source-only.txt")
    _git(clone, "commit", "-m", "source-only")
    incomplete_source = _git(clone, "rev-parse", "HEAD").strip()
    missing_blob = _git(clone, "rev-parse", f"{incomplete_source}:source-only.txt").strip()
    object_path = clone / ".git" / "objects" / missing_blob[:2] / missing_blob[2:]
    assert object_path.is_file()
    object_path.chmod(object_path.stat().st_mode | stat.S_IWRITE)
    object_path.unlink()
    assert _git(clone, "cat-file", "-t", incomplete_source).strip() == "commit"

    monkeypatch.setattr(
        resolver_module,
        "add_detached_worktree",
        lambda *_args, **_kwargs: pytest.fail("incomplete acquisition must not create a worktree"),
    )

    with pytest.raises(CloneError, match=r"reachable object closure.*incomplete"):
        resolve_workspace(
            _remote_request(remote, base, incomplete_source),
            cache=cache,
        )


def test_request_modes_reject_hybrid_or_incomplete_fields(tmp_path: Path) -> None:
    source = "a" * 40
    identity = RepositoryIdentity(
        ProviderId("fake"),
        "fake.example",
        "repo",
        "repo",
        canonical_url="https://fake.example/repo",
    )
    with pytest.raises(ValueError, match="cannot include remote"):
        WorkspaceRequest(
            mode="local",
            repo_path=str(tmp_path),
            remote_url=identity.canonical_url,
            source_sha=source,
        )
    with pytest.raises(ValueError, match="cannot include a local"):
        WorkspaceRequest(
            mode="remote",
            repo_path=str(tmp_path),
            remote_url=identity.canonical_url,
            repository=identity,
            authorization_resolver=lambda _url: None,
            source_sha=source,
        )
    with pytest.raises(ValueError, match="provider Git authorization"):
        WorkspaceRequest(
            mode="remote",
            remote_url=identity.canonical_url,
            repository=identity,
            source_sha=source,
        )


def test_request_rejects_symbolic_commit_coordinates(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        WorkspaceRequest(mode="local", repo_path=str(tmp_path), source_sha="HEAD")
