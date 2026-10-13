"""Explicit saved-review baselines; no implicit history selection or result reuse."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from roundtable.graph import (
    Configuration,
    graph_config_sha,
    require_compatible_fingerprint,
    resolve_session_configuration,
)
from roundtable.settings import resolve_artifact_path
from roundtable.types import (
    REVIEW_COMPLETE_KEY,
    REVIEW_INPUT_SHA_KEY,
    REVIEW_SCOPE_KEY,
    REVIEW_SETTINGS_KEY,
    ReviewScope,
    opaque_run_id,
    require_commit_id,
    review_input_sha,
)

from ._gitexec import GitError, run_git
from .replay import ReplayError, ReplaySession, load_replay_session


class IncrementalReviewError(ValueError):
    """The requested interval cannot safely continue the named review."""


@dataclass(frozen=True)
class ReviewBaseline:
    session: ReplaySession
    subject: Mapping[str, Any]
    scope: ReviewScope

    @property
    def source_sha(self) -> str:
        return require_commit_id(self.subject["sourceSha"])

    @property
    def parent_run_id(self) -> str:
        return opaque_run_id(self.session.session_dir.name)


def _read_trace(session: ReplaySession) -> dict[str, Any]:
    value = json.loads((session.session_dir / "trace.json").read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise IncrementalReviewError("baseline trace must be a JSON object")
    return value


def load_review_baseline(
    reference: str | Path,
    configuration: Configuration,
    review_settings: Mapping[str, Any],
) -> ReviewBaseline:
    try:
        session = load_replay_session(resolve_artifact_path(reference))
        identity = resolve_session_configuration(session.session_dir)
        require_compatible_fingerprint(identity)
        if identity.graph_config_sha != graph_config_sha(configuration.root):
            raise IncrementalReviewError("baseline uses a different configuration")
        trace = _read_trace(session)
        return _validate_saved_baseline(session, trace, review_settings)
    except (OSError, ValueError, ReplayError) as err:
        raise IncrementalReviewError(
            f"unusable --since-review baseline: {err}. Request a full review without --since-review."
        ) from err


def _validate_saved_baseline(
    session: ReplaySession, trace: dict[str, Any], review_settings: Mapping[str, Any]
) -> ReviewBaseline:
    if trace.get(REVIEW_COMPLETE_KEY) is not True or not isinstance(trace.get("finishedAt"), str):
        raise IncrementalReviewError("baseline has no accepted complete review coverage")
    if trace.get(REVIEW_SETTINGS_KEY) != dict(review_settings):
        raise IncrementalReviewError("baseline review settings/backend are incompatible")
    subject = trace.get("subject")
    if not isinstance(subject, dict) or REVIEW_SCOPE_KEY not in subject:
        raise IncrementalReviewError("baseline has no verified pinned review scope")
    scope = ReviewScope.from_dict(subject[REVIEW_SCOPE_KEY])
    require_commit_id(subject.get("sourceSha"))
    require_commit_id(subject.get("targetSha"))
    require_commit_id(subject.get("baseSha"))
    scope.validate_snapshot(subject["targetSha"], subject["sourceSha"])
    if session.context.review_scope != scope:
        raise IncrementalReviewError("baseline trace and replay scope disagree")
    if session.context.revision.source_sha != subject["sourceSha"]:
        raise IncrementalReviewError("baseline trace and replay source disagree")
    if session.context.revision.base_sha != subject["baseSha"]:
        raise IncrementalReviewError("baseline trace and replay base disagree")
    if session.context.revision.target_sha != subject["targetSha"]:
        raise IncrementalReviewError("baseline trace and replay target disagree")
    if subject.get("diffCommand") != f"git diff -M {scope.diff_range(subject['sourceSha'])}":
        raise IncrementalReviewError("baseline diff provenance is inconsistent")
    if "ReviewDiff" not in session.source_payloads:
        raise IncrementalReviewError("baseline has no saved review corpus")
    if trace.get(REVIEW_INPUT_SHA_KEY) != review_input_sha(session.source_payloads):
        raise IncrementalReviewError("baseline saved corpus fingerprint is missing or changed")
    return ReviewBaseline(session, subject, scope)


def _unique_merge_base(repo: Path, target: str, source: str) -> str:
    bases = run_git(["merge-base", "--all", target, source], str(repo)).stdout.split()
    if len(bases) != 1:
        raise IncrementalReviewError("incremental comparison has no unique full-review merge base")
    return require_commit_id(bases[0])


def validate_review_interval(
    baseline: ReviewBaseline,
    *,
    repo_path: Path,
    repository_identity: str,
    mode: str,
    pr_id: int | None,
    source_branch: str,
    target_sha: str,
    source_sha: str,
) -> ReviewScope:
    old = baseline.subject
    if not repository_identity or old.get("repositoryIdentity") != repository_identity:
        raise IncrementalReviewError("baseline belongs to a different or unverified repository")
    if old.get("mode") != mode or (mode == "pr" and old.get("prId") != pr_id):
        raise IncrementalReviewError("baseline belongs to a different review target")
    if mode != "pr" and old.get("sourceBranch") != source_branch:
        raise IncrementalReviewError("baseline belongs to a different branch lineage")
    if old.get("targetSha") != target_sha:
        raise IncrementalReviewError("original target changed; request a full review")
    try:
        run_git(["merge-base", "--is-ancestor", baseline.source_sha, source_sha], str(repo_path))
        before = _unique_merge_base(repo_path, target_sha, baseline.source_sha)
        after = _unique_merge_base(repo_path, target_sha, source_sha)
    except GitError as err:
        raise IncrementalReviewError(
            "baseline source is not an ancestor or history is incomplete"
        ) from err
    if before != after:
        raise IncrementalReviewError("full-review merge base changed; request a full review")
    return ReviewScope(
        "incremental", baseline.source_sha, "two-dot", baseline.source_sha, baseline.parent_run_id
    )


def hint_fingerprint(hint: str | None, hint_path: str | None) -> str:
    digest = hashlib.sha256((hint or "").encode("utf-8"))
    if hint_path:
        path = Path(hint_path).expanduser().resolve()
        files = [path] if path.is_file() else sorted(p for p in path.rglob("*") if p.is_file())
        for file in files:
            digest.update(str(file.relative_to(path.parent)).encode("utf-8"))
            digest.update(file.read_bytes())
    return digest.hexdigest()
