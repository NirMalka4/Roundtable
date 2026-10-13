"""Acquire exact objects and materialize a local or provider-remote snapshot."""

from __future__ import annotations

import contextlib
import os
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from roundtable.providers import (
    RemoteGitAuthorizationResolver,
    RepositoryIdentity,
)
from roundtable.types import require_commit_id

from .._gitexec import run_git
from ..target import (
    AcquisitionSource,
    ObjectProvenance,
    RepositoryTarget,
    ReviewTarget,
    RevisionTarget,
    local_cache_key,
    remote_cache_key,
)
from .clone_cache import CloneCache
from .locking import Lease
from .worktree import WorktreeError, add_detached_worktree, ensure_commits

MODE_MANAGED_SNAPSHOT = "managed-snapshot"


class WorkspaceError(RuntimeError):
    """Raised when a review workspace cannot be resolved."""


@dataclass(frozen=True)
class WorkspaceRequest:
    """One of the two canonical acquisition requests.

    ``local`` owns only an explicit filesystem repository. ``remote`` owns only a
    provider identity, canonical URL, and ephemeral authorization resolver.
    """

    mode: str  # 'local' | 'remote'
    repo_path: str | None = None
    remote_url: str | None = None
    repository: RepositoryIdentity | None = None
    authorization_resolver: RemoteGitAuthorizationResolver | None = field(
        default=None,
        repr=False,
        compare=False,
    )
    source_sha: str | None = None
    base_sha: str | None = None
    target_ref: str | None = None
    additional_commit_shas: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.source_sha is None:
            raise ValueError("workspace request requires an exact source commit")
        require_commit_id(self.source_sha)
        if self.base_sha is not None:
            require_commit_id(self.base_sha)
        for sha in self.additional_commit_shas:
            require_commit_id(sha)
        if self.mode == "local":
            if not self.repo_path:
                raise ValueError("local workspace request requires repo_path")
            if (
                self.remote_url is not None
                or self.repository is not None
                or self.authorization_resolver is not None
            ):
                raise ValueError("local workspace request cannot include remote acquisition fields")
        elif self.mode == "remote":
            if self.repo_path is not None:
                raise ValueError("remote workspace request cannot include a local repository path")
            if not self.remote_url or self.repository is None:
                raise ValueError(
                    "remote workspace request requires a canonical provider repository URL"
                )
            if self.authorization_resolver is None:
                raise ValueError("remote workspace request requires provider Git authorization")
            if (
                self.repository.canonical_url is not None
                and self.repository.canonical_url != self.remote_url
            ):
                raise ValueError("remote URL does not match the provider repository identity")
        else:
            raise ValueError(f"unknown workspace acquisition mode: {self.mode!r}")


@dataclass
class ReviewWorkspace:
    """A resolved review directory plus a best-effort, idempotent cleanup."""

    path: Path
    mode: str
    source_sha: str
    base_sha: str | None
    target: ReviewTarget
    clone_path: Path | None = None
    _cleanups: list[Callable[[], None]] = field(default_factory=list)
    _done: bool = False

    def cleanup(self) -> None:
        """Run registered teardown steps in reverse (worktree before lease)."""
        if self._done:
            return
        self._done = True
        for step in reversed(self._cleanups):
            with contextlib.suppress(Exception):
                step()

    def __enter__(self) -> ReviewWorkspace:
        return self

    def __exit__(self, *exc: object) -> None:
        self.cleanup()


def _snapshot_path(cache: CloneCache) -> Path:
    return cache.root.parent / "worktrees" / uuid.uuid4().hex[:16]


def _materialize(
    *,
    cache: CloneCache,
    owner_path: Path,
    target: ReviewTarget,
    lease: Lease | None,
    checkout_timeout_seconds: float,
) -> ReviewWorkspace:
    cleanups: list[Callable[[], None]] = []
    if lease is not None:
        cleanups.append(lease.release)
    try:
        handle = add_detached_worktree(
            owner_path,
            target.revision.source_commit,
            _snapshot_path(cache),
            timeout_seconds=checkout_timeout_seconds,
        )
        cleanups.append(handle.cleanup)
    except Exception:
        for step in reversed(cleanups):
            with contextlib.suppress(Exception):
                step()
        raise
    return ReviewWorkspace(
        path=handle.path,
        mode=MODE_MANAGED_SNAPSHOT,
        source_sha=target.revision.source_commit,
        base_sha=target.revision.base_commit,
        target=target,
        clone_path=owner_path,
        _cleanups=cleanups,
    )


def _revision(request: WorkspaceRequest) -> RevisionTarget:
    assert request.source_sha is not None
    return RevisionTarget(
        source_commit=request.source_sha,
        base_commit=request.base_sha,
        additional_commits=request.additional_commit_shas,
        base_label=request.target_ref,
    )


def _ensure_clean_local_repository(repo: Path) -> None:
    dirty = run_git(
        [
            *(["-c", "core.autocrlf=true"] if os.name == "nt" else []),
            "status",
            "--porcelain=v1",
            "--untracked-files=normal",
        ],
        str(repo),
    ).stdout
    if not dirty:
        return
    categories = []
    if any(line[:2] == "??" for line in dirty.splitlines()):
        categories.append("untracked")
    if any(line[:1] not in (" ", "?") for line in dirty.splitlines()):
        categories.append("staged")
    if any(len(line) > 1 and line[1] not in (" ", "?") for line in dirty.splitlines()):
        categories.append("unstaged")
    raise WorkspaceError(
        "local review requires a clean committed branch; unsupported "
        + ", ".join(categories or ["working-tree"])
        + " changes are present"
    )


def resolve_workspace(
    request: WorkspaceRequest,
    *,
    cache: CloneCache,
    checkout_timeout_seconds: float = 600.0,
) -> ReviewWorkspace:
    """Resolve one explicit local or synchronized provider-remote request."""
    revision = _revision(request)
    if request.mode == "local":
        assert request.repo_path is not None
        repository_path = Path(request.repo_path).resolve()
        _ensure_clean_local_repository(repository_path)
        try:
            ensure_commits(repository_path, revision.required_commits)
        except WorktreeError as err:
            raise WorkspaceError(str(err)) from err
        common = run_git(
            ["rev-parse", "--path-format=absolute", "--git-common-dir"],
            str(repository_path),
        ).stdout.strip()
        cache_identity = local_cache_key(str(Path(common).resolve()))
        target = ReviewTarget(
            repository=RepositoryTarget(
                display_name=repository_path.name,
                cache_key=cache_identity,
            ),
            revision=revision,
            acquisition=AcquisitionSource(ObjectProvenance.EXPLICIT_LOCAL_REPOSITORY),
        )
        acquired = cache.acquire_local_snapshot(
            repository_path,
            cache_identity=cache_identity,
            required_commits=revision.required_commits,
        )
        return _materialize(
            cache=cache,
            owner_path=acquired.path,
            target=target,
            lease=acquired.lease,
            checkout_timeout_seconds=checkout_timeout_seconds,
        )

    assert request.mode == "remote"
    assert request.remote_url is not None
    assert request.repository is not None
    assert request.authorization_resolver is not None
    target = ReviewTarget(
        repository=RepositoryTarget(
            display_name=request.repository.display_name,
            cache_key=remote_cache_key(request.remote_url),
            provider=str(request.repository.provider),
            provider_identity=request.repository.locator,
            normalized_remote=request.repository.canonical_url,
        ),
        revision=revision,
        acquisition=AcquisitionSource(
            ObjectProvenance.PROVIDER_VERIFIED_REMOTE,
            remote_url=request.remote_url,
        ),
    )
    acquired = cache.acquire(
        request.remote_url,
        source_sha=revision.source_commit,
        base_sha=revision.base_commit,
        additional_commit_shas=revision.additional_commits,
        authorization_resolver=request.authorization_resolver,
    )
    return _materialize(
        cache=cache,
        owner_path=acquired.path,
        target=target,
        lease=acquired.lease,
        checkout_timeout_seconds=checkout_timeout_seconds,
    )


def resolve_bundle_workspace(
    *,
    bundle_path: Path,
    cache_identity: str,
    display_name: str,
    source_sha: str,
    base_sha: str | None,
    target_ref: str | None,
    additional_commit_shas: tuple[str, ...],
    cache: CloneCache,
    checkout_timeout_seconds: float = 600.0,
) -> ReviewWorkspace:
    """Restore a replay bundle without introducing a third acquisition mode."""
    revision = RevisionTarget(
        source_commit=source_sha,
        base_commit=base_sha,
        additional_commits=additional_commit_shas,
        base_label=target_ref,
    )
    target = ReviewTarget(
        repository=RepositoryTarget(display_name=display_name, cache_key=cache_identity),
        revision=revision,
        acquisition=AcquisitionSource(
            ObjectProvenance.REPLAY_BUNDLE,
            replay_bundle=str(bundle_path),
        ),
    )
    clone_path = cache.ensure_bundle(
        bundle_path,
        cache_identity=cache_identity,
        required_commits=revision.required_commits,
    )
    lease = cache.lease(clone_path)
    return _materialize(
        cache=cache,
        owner_path=clone_path,
        target=target,
        lease=lease,
        checkout_timeout_seconds=checkout_timeout_seconds,
    )
