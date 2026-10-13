"""Build explicit review workspaces from workspace settings."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from roundtable.bundle import home_root

from .clone_cache import CloneCache
from .resolver import (
    ReviewWorkspace,
    WorkspaceRequest,
    resolve_bundle_workspace,
    resolve_workspace,
)

if TYPE_CHECKING:
    from roundtable.settings import WorkspaceSettings

DEFAULT_CLONE_CACHE_DIR = home_root() / "clones"


def clone_cache_root(settings: WorkspaceSettings) -> Path:
    """The clone-cache root: the configured dir, else the built-in default."""
    if settings.clone_cache_dir:
        return Path(settings.clone_cache_dir).expanduser()
    return DEFAULT_CLONE_CACHE_DIR


def build_clone_cache(settings: WorkspaceSettings) -> CloneCache:
    root = clone_cache_root(settings)
    return CloneCache(
        root=root,
        max_gb=float(settings.clone_cache_max_gb),
        ttl_days=float(settings.clone_cache_ttl_days),
    )


def reconcile_orphans(settings: WorkspaceSettings) -> list[Path]:
    """Best-effort lease-aware reclamation after a crashed prior review."""
    try:
        return build_clone_cache(settings).gc()
    except Exception:
        return []


def build_review_workspace(
    request: WorkspaceRequest,
    *,
    settings: WorkspaceSettings,
) -> ReviewWorkspace:
    """Resolve one local or provider-remote request."""
    return resolve_workspace(
        request,
        cache=build_clone_cache(settings),
        checkout_timeout_seconds=settings.checkout_timeout_seconds,
    )


def build_bundle_workspace(
    *,
    bundle_path: Path,
    cache_identity: str,
    display_name: str,
    source_sha: str,
    base_sha: str | None,
    target_ref: str | None,
    additional_commit_shas: tuple[str, ...],
    settings: WorkspaceSettings,
) -> ReviewWorkspace:
    """Restore an exact replay object bundle using workspace cache settings."""
    return resolve_bundle_workspace(
        bundle_path=bundle_path,
        cache_identity=cache_identity,
        display_name=display_name,
        source_sha=source_sha,
        base_sha=base_sha,
        target_ref=target_ref,
        additional_commit_shas=additional_commit_shas,
        cache=build_clone_cache(settings),
        checkout_timeout_seconds=settings.checkout_timeout_seconds,
    )
