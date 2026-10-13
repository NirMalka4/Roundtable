"""Provider-neutral, immutable description of a review input.

Targets describe identity, revisions, provenance, and acquisition only.  They
deliberately contain no execution workspace path or local/PR workspace mode.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from enum import StrEnum

from roundtable.types import require_commit_id


class ComparisonType(StrEnum):
    THREE_DOT = "three-dot"
    TWO_DOT = "two-dot"


class ObjectProvenance(StrEnum):
    PROVIDER_VERIFIED_REMOTE = "provider_verified_remote"
    EXPLICIT_LOCAL_REPOSITORY = "explicit_local_repository"
    REPLAY_BUNDLE = "replay_bundle"


@dataclass(frozen=True)
class RepositoryTarget:
    display_name: str
    cache_key: str
    provider: str | None = None
    provider_identity: str | None = None
    normalized_remote: str | None = None


@dataclass(frozen=True)
class RevisionTarget:
    source_commit: str
    base_commit: str | None
    comparison: ComparisonType = ComparisonType.THREE_DOT
    additional_commits: tuple[str, ...] = ()
    source_label: str | None = None
    base_label: str | None = None

    def __post_init__(self) -> None:
        require_commit_id(self.source_commit)
        if self.base_commit is not None:
            require_commit_id(self.base_commit)
        for commit in self.additional_commits:
            require_commit_id(commit)

    @property
    def required_commits(self) -> tuple[str, ...]:
        return tuple(
            dict.fromkeys(
                (
                    self.source_commit,
                    *((self.base_commit,) if self.base_commit else ()),
                    *self.additional_commits,
                )
            )
        )


@dataclass(frozen=True)
class AcquisitionSource:
    provenance: ObjectProvenance
    remote_url: str | None = None
    replay_bundle: str | None = None


@dataclass(frozen=True)
class ReviewTarget:
    repository: RepositoryTarget
    revision: RevisionTarget
    acquisition: AcquisitionSource


def remote_cache_key(remote_url: str) -> str:
    from .workspace.remote_url import normalize_remote_url

    normalized = normalize_remote_url(remote_url) or remote_url.strip()
    return hashlib.sha256(f"remote:{normalized}".encode()).hexdigest()


def local_cache_key(common_directory: str) -> str:
    return hashlib.sha256(f"local:{common_directory}".encode()).hexdigest()
