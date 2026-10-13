"""clone_cache: bounded, GC'd object stores for review snapshots.

Provider-remote reviews clone only here — into a **sibling** of the artifacts tree
(``<clone_cache_dir>/<repo-key>``), never nested under a session's artifacts, so
a session cleanup can't take the shared clone with it. ``repo-key`` is a short
hash of the normalized remote URL, so the same repo always lands in the same slot
regardless of how its URL was spelled.

Remote clones contain complete objects. Every reuse performs a mandatory
authenticated fetch with pruning before the complete closure of every required
commit is verified and a detached worktree is created. Local reviews import the
same exact closure through a file-only transport into a separate generated
object store. Review workspaces are never sparse.

The store is bounded (``max_gb`` / ``ttl_days``) and GC'd, but a clone that a live
review still leases — or whose ``.git`` a registered worktree still shares — is
**never** collected, so GC can't pull the object store out from under an active
worktree. All clone/fetch/GC critical sections are serialized by a per-clone
:class:`DirLock`.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from roundtable.providers import RemoteGitAuthorization, RemoteGitAuthorizationResolver
from roundtable.types import require_commit_id

from .._gitexec import GitProfile, run_git
from .locking import DirLock, Lease, acquire_lease, has_active_lease
from .remote_url import normalize_remote_url
from .worktree import WorktreeError, ensure_complete_object_closure

_LOCK_SUFFIX = ".lock"
# The unversioned layout could contain promisor clones. Keep those slots as
# ordinary sibling GC candidates, but never reuse them as complete object stores.
_REMOTE_CACHE_LAYOUT_VERSION = "full-v2"

_GIT_DIAGNOSTIC_PREFIXES = ("fatal:", "error:", "warning:", "remote: error", "hint:")
_AUTH_FAILURE_MARKERS = (
    "authentication failed",
    "unable to get password",
    "could not read username",
    "terminal prompts disabled",
    "http 401",
    "http 403",
)


def _git_failure_detail(stderr: str, *, limit: int = 400) -> str:
    """Summarize why a git command failed, keeping diagnostics over progress noise.

    Git overwrites a single stderr progress line with ``\\r``, so the head of the
    stream is counters rather than the failure; prefer diagnostic lines and
    otherwise fall back to the tail.
    """
    lines = [line.strip() for line in stderr.replace("\r", "\n").split("\n") if line.strip()]
    if not lines:
        return ""
    diagnostics = [line for line in lines if line.lower().startswith(_GIT_DIAGNOSTIC_PREFIXES)]
    return " | ".join((diagnostics or lines)[-3:])[-limit:]


def _looks_like_auth_failure(stderr: str) -> bool:
    lowered = stderr.lower()
    return any(marker in lowered for marker in _AUTH_FAILURE_MARKERS)


def _require_credential_free_remote(remote_url: str) -> None:
    try:
        parsed = urlsplit(remote_url)
    except ValueError as err:
        raise CloneError("managed clone remote URL is invalid") from err
    if parsed.scheme and (
        parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise CloneError("managed clone remote URL must not contain credentials or query data")


class CloneError(RuntimeError):
    """Raised when a managed object store cannot be acquired."""


def repo_key(remote_url: str) -> str:
    """Stable, layout-versioned remote slot name (normalized key hashed)."""
    normalized = normalize_remote_url(remote_url) or remote_url.strip()
    digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
    # A human-readable prefix aids debugging without affecting uniqueness.
    tail = normalized.rstrip("/").rsplit("/", 1)[-1] or "repo"
    safe_tail = "".join(c for c in tail if c.isalnum() or c in "-_.")[:32]
    versioned = f"{_REMOTE_CACHE_LAYOUT_VERSION}-{digest}"
    return f"{safe_tail}-{versioned}" if safe_tail else versioned


@dataclass
class AcquiredClone:
    """A synchronized or imported object store and its active-use lease."""

    path: Path
    lease: Lease


@dataclass
class CloneCache:
    """A directory of complete managed object stores with lease-aware GC."""

    root: Path
    max_gb: float
    ttl_days: float

    def path_for(self, remote_url: str) -> Path:
        return Path(self.root) / repo_key(remote_url)

    def path_for_identity(self, identity: str) -> Path:
        """Return a short managed slot for an opaque repository identity."""
        return Path(self.root) / hashlib.sha256(identity.encode("utf-8")).hexdigest()[:20]

    def _lock_for(self, clone_path: Path, *, heartbeat: bool = False) -> DirLock:
        return DirLock(Path(str(clone_path) + _LOCK_SUFFIX), heartbeat=heartbeat)

    def ensure(
        self,
        remote_url: str,
        *,
        source_sha: str | None = None,
        base_sha: str | None = None,
        additional_commit_shas: tuple[str, ...] = (),
        authorization_resolver: RemoteGitAuthorizationResolver | None = None,
    ) -> Path:
        """Synchronize a durable clone and release its lease before returning.

        Production workspace acquisition uses :meth:`acquire`; this convenience
        wrapper supports cache maintenance and focused callers that need no
        worktree lifetime.
        """
        acquired = self.acquire(
            remote_url,
            source_sha=source_sha,
            base_sha=base_sha,
            additional_commit_shas=additional_commit_shas,
            authorization_resolver=authorization_resolver,
        )
        acquired.lease.release()
        return acquired.path

    def acquire(
        self,
        remote_url: str,
        *,
        source_sha: str | None = None,
        base_sha: str | None = None,
        additional_commit_shas: tuple[str, ...] = (),
        authorization_resolver: RemoteGitAuthorizationResolver | None = None,
    ) -> AcquiredClone:
        """Return a freshly synchronized clone under an active-use lease.

        Reuse is never an offline fallback: an existing clone has its canonical
        origin restored and must complete a fetch with pruning before any required
        object is accepted. Exact historic commits are fetched and pinned only when
        the synchronized refs still do not contain them.
        """
        _require_credential_free_remote(remote_url)
        required = tuple(
            require_commit_id(sha) for sha in (source_sha, base_sha) if sha is not None
        ) + tuple(require_commit_id(sha) for sha in additional_commit_shas)
        required = tuple(dict.fromkeys(required))
        clone_path = self.path_for(remote_url)
        lease: Lease | None = None
        with self._lock_for(clone_path):
            try:
                if (clone_path / ".git").exists():
                    lease = self.lease(clone_path)
                    self._reset_origin(clone_path, remote_url)
                    fetched = self._run_remote(
                        ["fetch", "--prune", "--no-tags", "origin"],
                        clone_path,
                        remote_url,
                        authorization_resolver,
                        timeout=600.0,
                    )
                    if not fetched.ok:
                        raise CloneError(
                            "could not synchronize managed clone from its canonical origin: "
                            f"{_git_failure_detail(fetched.stderr)}"
                        )
                else:
                    _rmtree_quiet(clone_path)
                    self._clone(
                        remote_url,
                        clone_path,
                        authorization_resolver=authorization_resolver,
                    )
                    self._configure(clone_path)
                    self._reset_origin(clone_path, remote_url)
                    lease = self.lease(clone_path)
                self._acquire_required_commits(
                    clone_path,
                    remote_url,
                    required,
                    authorization_resolver,
                )
            except Exception:
                if lease is not None:
                    lease.release()
                raise
        assert lease is not None
        return AcquiredClone(clone_path, lease)

    def acquire_local_snapshot(
        self,
        repository_path: Path,
        *,
        cache_identity: str,
        required_commits: tuple[str, ...],
    ) -> AcquiredClone:
        """Import exact local commits into an isolated generated object store.

        Only committed objects cross the file-only fetch boundary. The source
        repository's remotes, configuration, hooks, refs, attributes outside
        commits, checkout state, and dirty files are not copied.
        """
        required = tuple(dict.fromkeys(require_commit_id(sha) for sha in required_commits))
        if not required:
            raise CloneError("local snapshot acquisition requires at least one commit")
        source_path = Path(repository_path).resolve()
        clone_path = self.path_for_identity(cache_identity)
        lease: Lease | None = None
        with self._lock_for(clone_path):
            try:
                if not (clone_path / ".git").exists():
                    _rmtree_quiet(clone_path)
                    clone_path.parent.mkdir(parents=True, exist_ok=True)
                    clone_path.mkdir(exist_ok=True)
                    initialized = run_git(
                        ["init", "--initial-branch=roundtable-managed"],
                        str(clone_path),
                        check=False,
                        profile=GitProfile.WORKTREE,
                    )
                    if not initialized.ok:
                        _rmtree_quiet(clone_path)
                        raise CloneError(
                            "could not initialize local snapshot object store: "
                            f"{_git_failure_detail(initialized.stderr)}"
                        )
                self._configure(clone_path)
                imported = run_git(
                    [
                        "fetch",
                        "--no-tags",
                        "--no-write-fetch-head",
                        str(source_path),
                        *(f"{sha}:refs/roundtable/objects/{sha}" for sha in required),
                    ],
                    str(clone_path),
                    timeout=600.0,
                    check=False,
                    profile=GitProfile.LOCAL_IMPORT,
                )
                if not imported.ok:
                    raise CloneError(
                        "could not import the required commits from the selected local "
                        f"repository: {_git_failure_detail(imported.stderr)}"
                    )
                remotes = run_git(["remote"], str(clone_path), check=False)
                if not remotes.ok or remotes.stdout.strip():
                    raise CloneError("local snapshot object store unexpectedly persisted a remote")
                try:
                    ensure_complete_object_closure(clone_path, required)
                except WorktreeError as err:
                    raise CloneError(str(err)) from err
                # The lock excludes GC until this lease exists. The caller keeps
                # it through worktree teardown.
                lease = self.lease(clone_path)
            except Exception:
                if lease is not None:
                    lease.release()
                raise
        assert lease is not None
        return AcquiredClone(clone_path, lease)

    def ensure_bundle(
        self,
        bundle_path: Path,
        *,
        cache_identity: str,
        required_commits: tuple[str, ...],
    ) -> Path:
        """Import a validated replay bundle into generated managed storage."""
        required = tuple(dict.fromkeys(require_commit_id(sha) for sha in required_commits))
        clone_path = self.path_for_identity(cache_identity)
        with self._lock_for(clone_path, heartbeat=True):
            if not (clone_path / ".git").exists():
                clone_path.parent.mkdir(parents=True, exist_ok=True)
                clone_path.mkdir(exist_ok=True)
                initialized = run_git(
                    ["init", "--initial-branch=roundtable-managed"],
                    str(clone_path),
                    check=False,
                    profile=GitProfile.WORKTREE,
                )
                if not initialized.ok:
                    raise CloneError(
                        f"could not initialize replay object store: {initialized.stderr}"
                    )
                self._configure(clone_path)
            imported = run_git(
                [
                    "fetch",
                    "--no-tags",
                    "--no-write-fetch-head",
                    str(bundle_path),
                    "refs/roundtable/replay/*:refs/roundtable/replay/*",
                ],
                str(clone_path),
                timeout=None,
                check=False,
                profile=GitProfile.BUNDLE,
            )
            if not imported.ok:
                raise CloneError(
                    f"could not import replay object bundle: {_git_failure_detail(imported.stderr)}"
                )
            try:
                ensure_complete_object_closure(clone_path, required)
            except WorktreeError as err:
                raise CloneError(str(err)) from err
        return clone_path

    def lease(self, clone_path: Path) -> Lease:
        """Acquire an active-use lease so GC won't collect ``clone_path``."""
        return acquire_lease(clone_path)

    def _run_remote(
        self,
        args: list[str],
        cwd: Path,
        remote_url: str,
        authorization_resolver: RemoteGitAuthorizationResolver | None,
        *,
        timeout: float,
    ):
        authorization = (
            authorization_resolver(remote_url) if authorization_resolver is not None else None
        )
        if authorization is not None and not isinstance(authorization, RemoteGitAuthorization):
            raise CloneError("remote Git authorization resolver returned an invalid value")
        return run_git(
            args,
            str(cwd),
            timeout=timeout,
            check=False,
            profile=GitProfile.REMOTE_FETCH,
            http_extra_header=(
                authorization.http_extra_header if authorization is not None else None
            ),
        )

    def _clone(
        self,
        remote_url: str,
        clone_path: Path,
        *,
        authorization_resolver: RemoteGitAuthorizationResolver | None,
    ) -> None:
        clone_path.parent.mkdir(parents=True, exist_ok=True)
        full = self._run_remote(
            ["clone", "--no-local", remote_url, str(clone_path)],
            clone_path.parent,
            remote_url,
            authorization_resolver,
            timeout=3600.0,
        )
        if full.ok:
            return
        _rmtree_quiet(clone_path)
        if _looks_like_auth_failure(full.stderr):
            raise CloneError(
                f"could not authenticate managed clone: {_git_failure_detail(full.stderr)}"
            )
        raise CloneError(f"could not clone {remote_url}: {_git_failure_detail(full.stderr)}")

    def _reset_origin(self, clone_path: Path, remote_url: str) -> None:
        current = run_git(["remote", "get-url", "origin"], str(clone_path), check=False)
        operation = ["remote", "set-url", "origin", remote_url]
        if not current.ok:
            operation = ["remote", "add", "origin", remote_url]
        changed = run_git(operation, str(clone_path), check=False)
        if not changed.ok:
            raise CloneError(
                "could not restore the managed clone's canonical origin: "
                f"{_git_failure_detail(changed.stderr)}"
            )
        run_git(
            ["config", "--local", "--unset-all", "remote.origin.pushurl"],
            str(clone_path),
            check=False,
        )
        self._scrub_persisted_credentials(clone_path)
        verified = run_git(["remote", "get-url", "origin"], str(clone_path), check=False)
        if not verified.ok or verified.stdout.strip() != remote_url:
            raise CloneError("managed clone origin did not match the canonical repository URL")

    def _scrub_persisted_credentials(self, clone_path: Path) -> None:
        names = run_git(
            [
                "config",
                "--local",
                "--name-only",
                "--get-regexp",
                r"^(credential\.|core\.askpass$|http\..*extraheader$|http\.extraheader$)",
            ],
            str(clone_path),
            check=False,
        )
        for key in dict.fromkeys(names.stdout.splitlines()):
            if key:
                run_git(
                    ["config", "--local", "--unset-all", key],
                    str(clone_path),
                    check=False,
                )

    def _acquire_required_commits(
        self,
        clone_path: Path,
        remote_url: str,
        required: tuple[str, ...],
        authorization_resolver: RemoteGitAuthorizationResolver | None,
    ) -> None:
        def present(sha: str) -> bool:
            result = run_git(["cat-file", "-t", sha], str(clone_path), check=False)
            return result.ok and result.stdout.strip() == "commit"

        failures: dict[str, str] = {}
        for sha in (sha for sha in required if not present(sha)):
            fetched = self._run_remote(
                [
                    "fetch",
                    "--no-tags",
                    "--no-write-fetch-head",
                    "origin",
                    f"{sha}:refs/roundtable/objects/{sha}",
                ],
                clone_path,
                remote_url,
                authorization_resolver,
                timeout=300.0,
            )
            if not fetched.ok:
                failures[sha] = _git_failure_detail(fetched.stderr)
        missing = tuple(sha for sha in required if not present(sha))
        if missing:
            details = "; ".join(
                f"{sha}: {failures.get(sha, 'not advertised by the provider')}" for sha in missing
            )
            raise CloneError(f"required commit object(s) could not be acquired: {details}")
        try:
            ensure_complete_object_closure(clone_path, required)
        except WorktreeError as err:
            raise CloneError(str(err)) from err
        for sha in required:
            pinned = run_git(
                ["update-ref", f"refs/roundtable/objects/{sha}", sha],
                str(clone_path),
                check=False,
            )
            if not pinned.ok:
                raise CloneError(f"could not preserve acquired commit {sha} in the managed cache")

    def _configure(self, clone_path: Path) -> None:
        # Persist for later worktree checkouts, which share this clone's config.
        run_git(["config", "core.longpaths", "true"], str(clone_path), check=False)
        # These values are generated locally rather than inherited from a source.
        for key in (
            "core.hooksPath",
            "core.fsmonitor",
            "diff.external",
            "core.alternateRefsCommand",
        ):
            run_git(["config", "--unset-all", key], str(clone_path), check=False)
        run_git(["config", "gc.auto", "0"], str(clone_path), check=False)
        run_git(["config", "maintenance.auto", "false"], str(clone_path), check=False)
        alternates = clone_path / ".git" / "objects" / "info" / "alternates"
        with contextlib.suppress(OSError):
            alternates.unlink()

    def gc(self) -> list[Path]:
        """Collect clones past TTL or over the size budget; skip leased/in-use.

        Returns the paths deleted. Never touches a clone with an active lease or a
        registered (non-main) worktree.
        """
        root = Path(self.root)
        if not root.is_dir():
            return []
        clones = [p for p in root.iterdir() if p.is_dir() and not p.name.endswith(_LOCK_SUFFIX)]

        deleted: list[Path] = []
        ttl_seconds = self.ttl_days * 86400
        now = _now()

        # Age-based sweep.
        survivors: list[Path] = []
        for clone in clones:
            if self._in_use(clone):
                survivors.append(clone)
                continue
            age = now - _mtime(clone)
            if ttl_seconds > 0 and age > ttl_seconds and self._collect(clone):
                deleted.append(clone)
            else:
                survivors.append(clone)

        # Size-budget sweep (LRU): drop oldest survivors until under budget.
        budget_bytes = self.max_gb * (1024**3)
        if budget_bytes > 0:
            sized = sorted(((c, _dir_size(c)) for c in survivors), key=lambda cs: _mtime(cs[0]))
            total = sum(size for _c, size in sized)
            for clone, size in sized:
                if total <= budget_bytes:
                    break
                if self._in_use(clone):
                    continue
                if self._collect(clone):
                    deleted.append(clone)
                    total -= size
        return deleted

    def _in_use(self, clone_path: Path) -> bool:
        if has_active_lease(clone_path):
            return True
        return _has_live_worktree(clone_path)

    def _collect(self, clone_path: Path) -> bool:
        """Remove a clone under its lock, re-checking in-use to avoid a race."""
        lock = self._lock_for(clone_path)
        try:
            lock.acquire()
        except Exception:
            return False
        try:
            if self._in_use(clone_path):
                return False
            _rmtree_quiet(clone_path)
            return not clone_path.exists()
        finally:
            lock.release()


def _has_live_worktree(clone_path: Path) -> bool:
    """True if the clone has any linked worktree besides its own main tree."""
    run_git(["worktree", "prune"], str(clone_path), check=False)
    listed = run_git(["worktree", "list", "--porcelain"], str(clone_path), check=False)
    if not listed.ok:
        return False
    # Each worktree is a block starting with "worktree <path>"; >1 block => linked.
    return listed.stdout.count("worktree ") > 1


def _rmtree_quiet(path: Path) -> None:
    """Delete a clone tree, clearing read-only bits git sets on pack objects.

    On Windows ``shutil.rmtree`` fails on read-only files (git marks objects
    read-only), so ``ignore_errors`` would silently leave the clone behind and GC
    would never reclaim space. The handler chmods the offending path writable and
    retries via the ``onexc`` hook (Python 3.12+).
    """
    if not Path(path).exists():
        return
    shutil.rmtree(path, onexc=_on_rm_error)


def _on_rm_error(func, path, _exc) -> None:
    try:
        os.chmod(path, stat.S_IWRITE)
        func(path)
    except OSError:
        pass


def _dir_size(path: Path) -> int:
    total = 0
    for current, _dirs, files in os.walk(path):
        for name in files:
            with contextlib.suppress(OSError):
                total += os.path.getsize(os.path.join(current, name))
    return total


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _now() -> float:
    import time

    return time.time()
