"""Explicit local and provider-remote review workspace acquisition."""

from .clone_cache import AcquiredClone, CloneCache, CloneError, repo_key
from .factory import (
    DEFAULT_CLONE_CACHE_DIR,
    build_bundle_workspace,
    build_clone_cache,
    build_review_workspace,
    clone_cache_root,
    reconcile_orphans,
)
from .locking import Lease, acquire_lease, has_active_lease
from .remote_url import canonical_ado_identity, normalize_remote_url
from .resolver import (
    MODE_MANAGED_SNAPSHOT,
    ReviewWorkspace,
    WorkspaceError,
    WorkspaceRequest,
    resolve_bundle_workspace,
    resolve_workspace,
)
from .worktree import (
    WorktreeError,
    WorktreeHandle,
    add_detached_worktree,
    ensure_commits,
    ensure_complete_object_closure,
    link_node_modules,
)

__all__ = [
    "DEFAULT_CLONE_CACHE_DIR",
    "MODE_MANAGED_SNAPSHOT",
    "AcquiredClone",
    "CloneCache",
    "CloneError",
    "Lease",
    "ReviewWorkspace",
    "WorkspaceError",
    "WorkspaceRequest",
    "WorktreeError",
    "WorktreeHandle",
    "acquire_lease",
    "add_detached_worktree",
    "build_bundle_workspace",
    "build_clone_cache",
    "build_review_workspace",
    "canonical_ado_identity",
    "clone_cache_root",
    "ensure_commits",
    "ensure_complete_object_closure",
    "has_active_lease",
    "link_node_modules",
    "normalize_remote_url",
    "reconcile_orphans",
    "repo_key",
    "resolve_bundle_workspace",
    "resolve_workspace",
]
