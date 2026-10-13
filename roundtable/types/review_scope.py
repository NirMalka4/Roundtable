"""Immutable review interval shared by capture, delivery, and adoption."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

REVIEW_SCOPE_KEY = "reviewScope"
REVIEW_COMPLETE_KEY = "reviewComplete"
REVIEW_SETTINGS_KEY = "reviewSettings"
REVIEW_INPUT_SHA_KEY = "reviewInputSha"
_COMMIT_ID = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")
_RUN_ID = re.compile(r"[0-9a-f]{64}")
_SCOPE_KEYS = frozenset(
    {"kind", "comparisonBaseSha", "comparison", "effectiveBaseSha", "parentRunId"}
)


def require_commit_id(value: object) -> str:
    if not isinstance(value, str) or not _COMMIT_ID.fullmatch(value):
        raise ValueError("review coordinates require full hexadecimal commit IDs")
    return value


def opaque_run_id(session_id: str) -> str:
    return hashlib.sha256(session_id.encode("utf-8")).hexdigest()


def review_input_sha(payloads: Mapping[str, str]) -> str:
    encoded = json.dumps(dict(payloads), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ReviewScope:
    kind: Literal["full", "incremental"]
    comparison_base_sha: str
    comparison: Literal["three-dot", "two-dot"]
    effective_base_sha: str
    parent_run_id: str | None = None

    def __post_init__(self) -> None:
        require_commit_id(self.comparison_base_sha)
        require_commit_id(self.effective_base_sha)
        if self.kind == "full":
            if self.comparison != "three-dot" or self.parent_run_id is not None:
                raise ValueError("full review scope requires three-dot and no parent")
        elif self.kind == "incremental":
            if self.comparison != "two-dot" or self.effective_base_sha != self.comparison_base_sha:
                raise ValueError("incremental scope requires a two-dot source-tree comparison")
            if not isinstance(self.parent_run_id, str) or not _RUN_ID.fullmatch(self.parent_run_id):
                raise ValueError("incremental scope requires an opaque parent run ID")
        else:
            raise ValueError(f"unsupported review scope: {self.kind!r}")

    def validate_snapshot(self, target_sha: str, source_sha: str) -> None:
        require_commit_id(target_sha)
        require_commit_id(source_sha)
        if self.kind == "full" and self.comparison_base_sha != target_sha:
            raise ValueError("full scope comparison base does not match snapshot target")

    def diff_range(self, source_sha: str) -> str:
        separator = "..." if self.comparison == "three-dot" else ".."
        return f"{self.comparison_base_sha}{separator}{require_commit_id(source_sha)}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "comparisonBaseSha": self.comparison_base_sha,
            "comparison": self.comparison,
            "effectiveBaseSha": self.effective_base_sha,
            "parentRunId": self.parent_run_id,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> ReviewScope:
        if not isinstance(value, Mapping) or set(value) != _SCOPE_KEYS:
            raise ValueError("reviewScope must contain exactly the supported scope fields")
        return cls(
            kind=value["kind"],
            comparison_base_sha=value["comparisonBaseSha"],
            comparison=value["comparison"],
            effective_base_sha=value["effectiveBaseSha"],
            parent_run_id=value["parentRunId"],
        )
