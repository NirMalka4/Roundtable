"""Unit tests for complete managed object stores with lease-aware GC."""

from __future__ import annotations

import hashlib
import os
import subprocess
import time
from pathlib import Path

import pytest

from roundtable.inputs._gitexec import GitResult
from roundtable.inputs.workspace import clone_cache as clone_cache_module
from roundtable.inputs.workspace.clone_cache import (
    CloneCache,
    CloneError,
    _git_failure_detail,
    repo_key,
)
from roundtable.inputs.workspace.locking import has_active_lease
from roundtable.inputs.workspace.remote_url import normalize_remote_url
from roundtable.inputs.workspace.worktree import add_detached_worktree
from roundtable.providers import RemoteGitAuthorization


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(proc.stderr.decode("utf-8", "replace"))
    return proc.stdout.decode("utf-8", "replace")


def _source_repo(path: Path) -> str:
    """A normal repo usable as a clone source; returns its HEAD sha."""
    path.mkdir(parents=True)
    _git(path, "init", "-b", "main")
    _git(path, "config", "user.email", "t@e.com")
    _git(path, "config", "user.name", "T")
    _git(path, "config", "commit.gpgsign", "false")
    (path / "f.txt").write_text("v1\n", encoding="utf-8")
    _git(path, "add", "-A")
    _git(path, "commit", "-m", "c1")
    return _git(path, "rev-parse", "HEAD").strip()


def _cache(tmp_path: Path, **kw) -> CloneCache:
    return CloneCache(
        root=tmp_path / "cache",
        max_gb=kw.get("max_gb", 100.0),
        ttl_days=kw.get("ttl_days", 30.0),
    )


def _legacy_repo_key(remote_url: str) -> str:
    """Return the pre-full-clone, unversioned cache key."""
    normalized = normalize_remote_url(remote_url) or remote_url.strip()
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
    tail = normalized.rstrip("/").rsplit("/", 1)[-1] or "repo"
    safe_tail = "".join(c for c in tail if c.isalnum() or c in "-_.")[:32]
    return f"{safe_tail}-{digest}" if safe_tail else digest


def test_repo_key_stable_across_url_spellings() -> None:
    a = repo_key("https://dev.azure.com/org/proj/_git/Repo.git")
    b = repo_key("git@ssh.dev.azure.com:v3/org/proj/Repo")
    assert a == b


def test_repo_key_shared_by_both_ado_hosts() -> None:
    """One repo must occupy one cache slot however its PR URL spelled the host."""
    a = repo_key("https://contoso.visualstudio.com/ExampleProject/_git/ExampleRepo")
    b = repo_key("https://dev.azure.com/contoso/ExampleProject/_git/ExampleRepo")
    assert a == b


def test_pre_full_clone_promisor_slot_is_ignored_and_remains_gc_candidate(
    tmp_path: Path,
) -> None:
    src = tmp_path / "src"
    head = _source_repo(src)
    cache = _cache(tmp_path, ttl_days=1.0)
    cache.root.mkdir(parents=True)
    legacy = cache.root / _legacy_repo_key(str(src))
    _git(cache.root, "clone", "--no-local", str(src), str(legacy))
    _git(legacy, "config", "remote.origin.promisor", "true")

    clone = cache.ensure(str(src), source_sha=head)

    assert clone == cache.path_for(str(src))
    assert clone != legacy
    assert legacy.exists()
    assert "remote.origin.promisor" not in _git(clone, "config", "--local", "--list")

    old = time.time() - 3 * 86400
    os.utime(legacy, (old, old))
    deleted = cache.gc()
    assert legacy in deleted
    assert not legacy.exists()
    assert clone.exists()


def test_ensure_clones_then_reuses(tmp_path: Path) -> None:
    src = tmp_path / "src"
    head = _source_repo(src)
    cache = _cache(tmp_path)

    clone = cache.ensure(str(src), source_sha=head)
    assert (clone / ".git").exists()
    assert clone == cache.path_for(str(src))

    # Second call reuses the same directory (no re-clone).
    clone2 = cache.ensure(str(src), source_sha=head)
    assert clone2 == clone


def test_bundle_import_has_no_timeout_and_uses_heartbeat_lock(tmp_path, monkeypatch) -> None:
    src = tmp_path / "src"
    head = _source_repo(src)
    ref = "refs/roundtable/replay/session/0"
    _git(src, "update-ref", ref, head)
    bundle = tmp_path / "objects.bundle"
    _git(src, "bundle", "create", str(bundle), ref)
    cache = _cache(tmp_path)
    run_git = clone_cache_module.run_git
    imported = []
    locks = []
    lock_for = cache._lock_for

    def record_lock(path, **kwargs):
        lock = lock_for(path, **kwargs)
        locks.append(lock)
        return lock

    def record_git(args, cwd, **kwargs):
        if args[0] == "fetch":
            imported.append(kwargs)
        return run_git(args, cwd, **kwargs)

    monkeypatch.setattr(cache, "_lock_for", record_lock)
    monkeypatch.setattr(clone_cache_module, "run_git", record_git)
    clone = cache.ensure_bundle(bundle, cache_identity="bundle", required_commits=(head,))

    assert _git(clone, "cat-file", "-t", head).strip() == "commit"
    assert len(imported) == 1
    assert imported[0]["timeout"] is None
    assert locks[0].heartbeat
    assert locks[0]._heartbeat_thread is None


def test_ensure_offline_failure_raises(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    with pytest.raises(CloneError):
        cache.ensure(str(tmp_path / "does-not-exist"))


def test_clone_enables_longpaths_on_the_clone_itself(tmp_path: Path, monkeypatch) -> None:
    """The one full clone receives central long-path policy before checkout."""
    src = tmp_path / "src"
    head = _source_repo(src)
    cache = _cache(tmp_path)
    invocations: list[list[str]] = []
    real_run_git = clone_cache_module.run_git

    def _spy(args, cwd, **kwargs):
        invocations.append(list(args))
        return real_run_git(args, cwd, **kwargs)

    monkeypatch.setattr(clone_cache_module, "run_git", _spy)
    cache.ensure(str(src), source_sha=head)

    clones = [args for args in invocations if "clone" in args]
    assert clones == [["clone", "--no-local", str(src), str(cache.path_for(str(src)))]]
    assert all("--filter=blob:none" not in args for args in clones)


def test_clone_failure_reports_the_git_diagnostic(tmp_path: Path) -> None:
    cache = _cache(tmp_path)
    with pytest.raises(CloneError, match="fatal:"):
        cache.ensure(str(tmp_path / "does-not-exist"))


def test_failure_detail_prefers_diagnostics_over_progress_noise() -> None:
    progress = "".join(f"Updating files:  {pct}% ({pct}/47435)\r" for pct in range(1, 97))
    stderr = (
        "Cloning into 'C:/clones/repo'...\r"
        + progress
        + "error: unable to create file deep/nested/name.tsx: Filename too long\n"
        + "fatal: unable to checkout working tree\n"
    )
    detail = _git_failure_detail(stderr)
    assert "Filename too long" in detail
    assert "fatal: unable to checkout working tree" in detail
    assert "Updating files" not in detail


def test_failure_detail_falls_back_to_the_tail() -> None:
    detail = _git_failure_detail("one\ntwo\nthree\nfour\nfive\n")
    assert "five" in detail
    assert "one" not in detail


def test_gc_collects_old_unleased_clone(tmp_path: Path) -> None:
    src = tmp_path / "src"
    _source_repo(src)
    cache = _cache(tmp_path, ttl_days=1.0)
    clone = cache.ensure(str(src))

    # Age the clone past its TTL.
    old = time.time() - 3 * 86400
    os.utime(clone, (old, old))
    deleted = cache.gc()
    assert clone in deleted
    assert not clone.exists()


def test_gc_skips_leased_clone(tmp_path: Path) -> None:
    src = tmp_path / "src"
    _source_repo(src)
    cache = _cache(tmp_path, ttl_days=1.0)
    clone = cache.ensure(str(src))
    lease = cache.lease(clone)
    try:
        old = time.time() - 3 * 86400
        os.utime(clone, (old, old))
        assert cache.gc() == []
        assert clone.exists()
    finally:
        lease.release()


def test_gc_skips_clone_with_live_worktree(tmp_path: Path) -> None:
    src = tmp_path / "src"
    head = _source_repo(src)
    cache = _cache(tmp_path, ttl_days=1.0)
    clone = cache.ensure(str(src), source_sha=head)
    handle = add_detached_worktree(clone, head, tmp_path / "session" / "wt")
    try:
        old = time.time() - 3 * 86400
        os.utime(clone, (old, old))
        assert cache.gc() == []
        assert clone.exists()
    finally:
        handle.cleanup()


def test_source_only_blob_checks_out_after_remote_becomes_unavailable(tmp_path: Path) -> None:
    src = tmp_path / "src"
    base = _source_repo(src)
    _git(src, "switch", "-c", "feature")
    (src / "source-only.txt").write_text("available offline\n", encoding="utf-8")
    _git(src, "add", "source-only.txt")
    _git(src, "commit", "-m", "source-only")
    source = _git(src, "rev-parse", "HEAD").strip()
    _git(src, "switch", "main")
    cache = _cache(tmp_path)

    acquired = cache.acquire(str(src), source_sha=source, base_sha=base)
    handle = None
    try:
        assert _git(acquired.path, "cat-file", "-e", f"{source}:source-only.txt") == ""
        src.rename(tmp_path / "remote-unavailable")
        handle = add_detached_worktree(
            acquired.path,
            source,
            tmp_path / "session" / "worktree",
        )
        assert (handle.path / "source-only.txt").read_text(encoding="utf-8") == (
            "available offline\n"
        )
    finally:
        if handle is not None:
            handle.cleanup()
        acquired.lease.release()


@pytest.mark.parametrize("required_field", ["base_sha", "additional_commit_shas"])
def test_cached_source_does_not_satisfy_missing_required_commit(
    tmp_path: Path, required_field: str
) -> None:
    src = tmp_path / "src"
    source = _source_repo(src)
    cache = _cache(tmp_path)
    clone = cache.ensure(str(src), source_sha=source)
    _git(clone, "remote", "remove", "origin")
    kwargs = {
        required_field: ("0" * 40,) if required_field == "additional_commit_shas" else "0" * 40
    }
    with pytest.raises(CloneError):
        cache.ensure(str(src), source_sha=source, **kwargs)
    assert _git(clone, "cat-file", "-t", source).strip() == "commit"
    assert _git(clone, "rev-parse", "HEAD").strip() == source


def test_cached_required_objects_never_bypass_mandatory_remote_sync(
    tmp_path: Path, monkeypatch
) -> None:
    src = tmp_path / "src"
    source = _source_repo(src)
    cache = _cache(tmp_path)
    clone = cache.ensure(str(src), source_sha=source)
    _git(clone, "remote", "remove", "origin")

    def must_not_clone(*args, **kwargs):
        pytest.fail("an existing object store must not be re-cloned")

    monkeypatch.setattr(cache, "_clone", must_not_clone)
    assert (
        cache.ensure(str(src), source_sha=source, base_sha=source, additional_commit_shas=(source,))
        == clone
    )
    assert _git(clone, "show", f"{source}:f.txt") == "v1\n"
    assert _git(clone, "remote", "get-url", "origin").strip() == str(src)


def test_clone_and_warm_fetch_receive_fresh_authorization_under_lease(
    tmp_path: Path, monkeypatch
) -> None:
    src = tmp_path / "src"
    source = _source_repo(src)
    cache = _cache(tmp_path)
    calls: list[tuple[list[str], str | None, bool]] = []
    auth_calls: list[str] = []
    real_run_git = clone_cache_module.run_git

    def authorize(remote_url: str) -> RemoteGitAuthorization:
        auth_calls.append(remote_url)
        return RemoteGitAuthorization(f"Authorization: Fake token-{len(auth_calls)}")

    def spy(args, cwd, **kwargs):
        calls.append(
            (
                list(args),
                kwargs.get("http_extra_header"),
                has_active_lease(Path(cwd)),
            )
        )
        return real_run_git(args, cwd, **kwargs)

    monkeypatch.setattr(clone_cache_module, "run_git", spy)
    clone = cache.ensure(
        str(src),
        source_sha=source,
        authorization_resolver=authorize,
    )
    cache.ensure(
        str(src),
        source_sha=source,
        authorization_resolver=authorize,
    )

    network = [call for call in calls if call[0][0] in {"clone", "fetch"}]
    assert network
    assert all(
        header and header.startswith("Authorization: Fake token-")
        for _args, header, _lease in network
    )
    warm_fetch = next(call for call in network if call[0][:3] == ["fetch", "--prune", "--no-tags"])
    assert warm_fetch[2] is True
    assert len({header for _args, header, _lease in network}) == len(network)
    persisted = subprocess.run(
        ["git", "config", "--local", "--get-all", "http.extraheader"],
        cwd=clone,
        capture_output=True,
        timeout=60,
    )
    assert persisted.returncode == 1 and persisted.stdout == b""


def test_public_clone_path_receives_no_authorization_header(tmp_path: Path, monkeypatch) -> None:
    src = tmp_path / "src"
    source = _source_repo(src)
    cache = _cache(tmp_path)
    headers: list[str | None] = []
    real_run_git = clone_cache_module.run_git

    def spy(args, cwd, **kwargs):
        if args[0] in {"clone", "fetch"}:
            headers.append(kwargs.get("http_extra_header"))
        return real_run_git(args, cwd, **kwargs)

    monkeypatch.setattr(clone_cache_module, "run_git", spy)
    cache.ensure(str(src), source_sha=source)

    assert headers and set(headers) == {None}


def test_warm_sync_failure_rejects_stale_cached_commit(tmp_path: Path, monkeypatch) -> None:
    src = tmp_path / "src"
    source = _source_repo(src)
    cache = _cache(tmp_path)
    clone = cache.ensure(str(src), source_sha=source)
    real_run_git = clone_cache_module.run_git

    def fail_sync(args, cwd, **kwargs):
        if args[:3] == ["fetch", "--prune", "--no-tags"]:
            assert has_active_lease(Path(cwd))
            return GitResult("", "fatal: injected sync failure", 128)
        return real_run_git(args, cwd, **kwargs)

    monkeypatch.setattr(clone_cache_module, "run_git", fail_sync)
    with pytest.raises(CloneError, match="synchronize"):
        cache.ensure(str(src), source_sha=source)
    assert _git(clone, "cat-file", "-t", source).strip() == "commit"


def test_required_historic_commit_is_pinned_across_remote_pruning(tmp_path: Path) -> None:
    src = tmp_path / "src"
    historic = _source_repo(src)
    cache = _cache(tmp_path)
    clone = cache.ensure(str(src), source_sha=historic)

    assert _git(clone, "rev-parse", f"refs/roundtable/objects/{historic}").strip() == historic


@pytest.mark.parametrize("field", ["source_sha", "base_sha", "additional_commit_shas"])
def test_cache_rejects_invalid_coordinates_before_cloning(tmp_path: Path, field: str) -> None:
    cache = _cache(tmp_path)
    value = ("HEAD",) if field == "additional_commit_shas" else "HEAD"
    with pytest.raises(ValueError):
        cache.ensure(str(tmp_path / "no-remote"), **{field: value})
    assert not cache.root.exists()
