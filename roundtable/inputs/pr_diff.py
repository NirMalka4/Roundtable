"""Compatibility facade for ADO metadata; values live in neutral providers."""

from __future__ import annotations

# Preserve historical authentication aliases and the shared urllib patch seam.
import urllib.request  # noqa: F401

from roundtable.ado_client import (
    ADO_RESOURCE_ID,
    ado_auth_header,
    ado_bearer_token,
    build_ado_base_url,
)
from roundtable.providers import ChangeRequestMetadata as PrMetadata

from .pr_reference import PrReference

_ADO_RESOURCE_ID = ADO_RESOURCE_ID
_ado_auth_header = ado_auth_header
_ado_bearer_token = ado_bearer_token
_build_ado_base_url = build_ado_base_url


def fetch_pr_metadata(pr: PrReference, *, timeout: float = 20.0) -> PrMetadata:
    from roundtable.ado import fetch_pr_metadata as fetch

    return fetch(pr, timeout=timeout)


def fetch_pr_by_merge_commit(
    repository: PrReference,
    merge_commit_sha: str,
    *,
    timeout: float = 20.0,
) -> tuple[PrReference, PrMetadata]:
    from roundtable.ado import fetch_pr_by_merge_commit as fetch

    return fetch(repository, merge_commit_sha, timeout=timeout)


__all__ = ["PrMetadata", "fetch_pr_by_merge_commit", "fetch_pr_metadata"]
