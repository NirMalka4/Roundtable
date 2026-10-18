"""GitHub saved-PR publication and historical run-scoped retraction."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal

from roundtable.delivery import (
    DefaultCommenter,
    PublishableResult,
    PublishOptions,
    UnpublishOptions,
    clean_markdown,
    min_severity_view,
    severity_ordered,
    summary_stable_hash,
    with_publication_footer,
    with_summary_scope,
)
from roundtable.graph import Configuration
from roundtable.settings import relative_artifact_path
from roundtable.types import require_commit_id

from .anchors import FilePatch, build_patch_index, classify, intersect_patch_index
from .client import GitHubClient, GitHubError
from .identity import api_path
from .ownership import Ownership, saved_pr
from .provider import metadata_from_body, read_live_target


@dataclass(frozen=True)
class PreparedComment:
    identity: str
    semantic_hash: str
    family: Literal["review", "issue"]
    endpoint: str
    payload: dict
    fallback_reason: str | None = None


@dataclass(frozen=True)
class CommentResult:
    identity: str
    family: str
    status: str
    comment_id: int | None = None
    detail: str = ""


@dataclass
class PublicationReport:
    results: list[CommentResult] = field(default_factory=list)
    total: int = 0
    eligible: int = 0
    skipped_by_threshold: int = 0
    partial_error: str | None = None
    dry_run_path: str | None = None

    @property
    def ok(self) -> bool:
        return self.partial_error is None and all(
            result.status in {"posted", "skipped", "reconciled", "removed", "absent", "planned"}
            for result in self.results
        )

    def to_dict(self) -> dict:
        return {**asdict(self), "ok": self.ok}


def _ownership(
    client: GitHubClient, subject: dict, session_dir: str, override: str | None
) -> Ownership:
    # Validate saved/override identity before any remote request.
    saved_pr(subject, override)
    user = client.get("/user")
    if not isinstance(user, dict):
        raise ValueError("GitHub authenticated author identity is unavailable")
    author_id = user.get("id")
    if type(author_id) is not int:
        raise ValueError("GitHub authenticated author identity is unavailable")
    return Ownership.from_subject(subject, Path(session_dir).name, author_id, override)


def _current_snapshot(client: GitHubClient, owner: Ownership) -> dict:
    body = client.get(api_path(owner.pr))
    metadata = metadata_from_body(body, owner.pr)
    metadata.target_commit_sha = read_live_target(client, owner.pr, metadata)
    if (metadata.target_commit_sha, metadata.source_commit_sha) != (
        owner.target_sha,
        owner.source_sha,
    ) or metadata.state != "open":
        raise ValueError(
            "Stale or closed GitHub PR: saved head/live target snapshot is not current; requires a new review"
        )
    return body


def _patch_index(client: GitHubClient, owner: Ownership, metadata: dict) -> dict[str, FilePatch]:
    files = client.paginate(api_path(owner.pr) + "/files?per_page=100")
    count = metadata.get("changed_files", -1)
    index = build_patch_index(files, count)
    if metadata["base"]["sha"] == owner.target_sha:
        return index
    # No paging parameters: GitHub returns all files (capped at 300) and the
    # comparison's final commit, even when its commit list exceeds 250 entries.
    comparison = client.get(
        f"/repos/{owner.pr.repository.locator}/compare/{owner.target_sha}...{owner.source_sha}"
    )
    reason = None
    compared: list[dict] = []
    try:
        base = require_commit_id(comparison["base_commit"]["sha"])
        merge_base = require_commit_id(comparison["merge_base_commit"]["sha"])
        if (
            base != owner.target_sha
            or require_commit_id(comparison["commits"][-1]["sha"]) != owner.source_sha
            or (owner.scope.kind == "full" and merge_base != owner.scope.effective_base_sha)
        ):
            raise ValueError
        compared = comparison["files"]
        if not isinstance(compared, list) or not all(isinstance(file, dict) for file in compared):
            raise ValueError
        if len(compared) >= 300:
            reason = "immutable comparison reached GitHub's 300-file limit; anchors unavailable"
    except (KeyError, IndexError, TypeError, ValueError):
        reason = "immutable comparison identity or file listing unavailable or inconsistent"
    if reason:
        return {name: FilePatch(unavailable=reason) for name in index}
    return intersect_patch_index(files, count, compared)


def _collections(client: GitHubClient, owner: Ownership) -> list[tuple[str, dict]]:
    root = f"/repos/{owner.pr.repository.locator}"
    review = client.paginate(api_path(owner.pr) + "/comments?per_page=100")
    issues = client.paginate(f"{root}/issues/{owner.pr.locator}/comments?per_page=100")
    for item in [*review, *issues]:
        if type(item.get("id")) is not int or item["id"] <= 0:
            raise GitHubError(
                "GitHub comment listing missing valid IDs; refusing incomplete inventory"
            )
    return [*(("review", item) for item in review), *(("issue", item) for item in issues)]


def _targets(result: PublishableResult, owner: Ownership) -> dict[str, str]:
    targets = {finding.id: finding.stable_hash for finding in result.all_findings}
    if len(targets) != len(result.all_findings) or "__summary__" in targets:
        raise ValueError("publication finding identities must be unique")
    targets["__summary__"] = summary_stable_hash(owner.run_id, result.all_findings)
    return targets


def prepare_comments(
    result: PublishableResult,
    owner: Ownership,
    index: dict[str, FilePatch],
    configuration: Configuration,
    options: PublishOptions,
    session_reference: str,
    review_complete: bool | None,
) -> tuple[list[PreparedComment], int]:
    view = min_severity_view(result.all_findings, options.min_severity, configuration)
    renderer = result.commenter or DefaultCommenter(configuration)
    root = f"/repos/{owner.pr.repository.locator}"
    issue_endpoint = f"{root}/issues/{owner.pr.locator}/comments"
    prepared: list[PreparedComment] = []
    targets = _targets(result, owner)
    for finding in severity_ordered(view, configuration):
        decision = classify(finding, index)
        inline = decision.kind == "inline"
        body = renderer.render_thread(finding, decision, session_id=session_reference)
        if not inline:
            location = f"{finding.file_path or '(no file)'}:{finding.start_line or '?'}"
            if finding.end_line is not None and finding.end_line != finding.start_line:
                location += f"-{finding.end_line}"
            body = (
                f"**Timeline fallback** · Source location: {clean_markdown(location)}\n\n"
                f"Reason: {clean_markdown(decision.downgrade_reason)}\n\n{body}"
            )
        body = with_summary_scope(body, owner.coverage())
        body = with_publication_footer(
            body,
            configuration,
            session_reference,
            source_agents=finding.source_agents,
        )
        payload: dict = {"body": owner.wrap(body, finding.id, finding.stable_hash)}
        if inline:
            payload.update(
                commit_id=owner.source_sha,
                path=decision.file_path,
                line=decision.end_line,
                side="RIGHT",
            )
            if decision.start_line != decision.end_line:
                payload.update(start_line=decision.start_line, start_side="RIGHT")
        prepared.append(
            PreparedComment(
                finding.id,
                finding.stable_hash,
                "review" if inline else "issue",
                api_path(owner.pr) + "/comments" if inline else issue_endpoint,
                payload,
                decision.downgrade_reason,
            )
        )
    render_summary = getattr(renderer, "render_planned_summary", None)
    if not callable(render_summary):
        render_summary = renderer.render_summary
    summary = render_summary(session_reference, result.verdict, result.all_findings, published=view)
    if not isinstance(summary, str):
        raise ValueError("summary renderer must return Markdown text")
    notices = []
    if review_complete is not True:
        notices.append(
            "**Saved review coverage is incomplete or unknown; not a whole-PR approval.**"
        )
    if not result.all_findings:
        notices.append(
            "Zero findings does not establish complete review coverage. Unreported coverage remains unknown."
        )
    summary = with_summary_scope(summary, owner.coverage(), notices=notices)
    summary = with_publication_footer(summary, configuration, session_reference)
    heading = re.search(r"(?m)^#{1,6}[ \t]+([^\n]+)", summary)
    title = heading[1].strip() if heading else f"Review — {result.verdict}"
    summary = (
        f"**Publication plan:** {len(view)} finding comment(s) selected, not confirmed delivered. "
        "Partial delivery is possible; consult the publish results for actual outcomes.\n\n"
        + summary
    )
    prepared.insert(
        0,
        PreparedComment(
            "__summary__",
            targets["__summary__"],
            "issue",
            issue_endpoint,
            {
                "body": owner.wrap(
                    summary,
                    "__summary__",
                    targets["__summary__"],
                    collapse_title=title,
                )
            },
        ),
    )
    return prepared, len(view)


def _matching(
    inventory: list[tuple[str, dict]],
    owner: Ownership,
    targets: dict[str, str],
) -> list[tuple[str, dict, str]]:
    return [
        (family, comment, identity)
        for family, comment in inventory
        if (identity := owner.match(comment, targets)) is not None
    ]


def _post_comment(
    client: GitHubClient,
    comment: PreparedComment,
    owner: Ownership,
) -> CommentResult:
    try:
        body = client.post(comment.endpoint, comment.payload)
        return CommentResult(comment.identity, comment.family, "posted", body["id"])
    except GitHubError as err:
        if not err.ambiguous:
            return CommentResult(comment.identity, comment.family, "failed", detail=str(err))
        try:
            matches = [
                item
                for family, item, _ in _matching(
                    _collections(client, owner),
                    owner,
                    {comment.identity: comment.semantic_hash},
                )
                if family == comment.family and item.get("body") == comment.payload["body"]
            ]
        except GitHubError:
            matches = []
        if len(matches) == 1:
            return CommentResult(comment.identity, comment.family, "reconciled", matches[0]["id"])
        return CommentResult(
            comment.identity,
            comment.family,
            "ambiguous",
            detail=f"{err}; exact ownership reconciliation found {len(matches)} comments; no POST retry",
        )


def _write_report(report: PublicationReport, session_dir: str, operation: str) -> None:
    (Path(session_dir) / f"github-{operation}-results.json").write_text(
        json.dumps(report.to_dict(), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )


def run_publish(
    result: PublishableResult,
    subject: dict,
    options: PublishOptions,
    configuration: Configuration,
    *,
    session_dir: str,
    client: GitHubClient,
    artifacts_root: str | Path | None = None,
    review_complete: bool | None = None,
) -> PublicationReport:
    if result.abort_reason:
        raise ValueError(result.abort_reason)
    owner = _ownership(client, subject, session_dir, options.pr_override)
    metadata = _current_snapshot(client, owner)
    inventory = _collections(client, owner)
    prepared, eligible = prepare_comments(
        result,
        owner,
        _patch_index(client, owner, metadata),
        configuration,
        options,
        relative_artifact_path(session_dir, artifacts_root),
        review_complete,
    )
    report = PublicationReport(
        total=len(result.all_findings),
        eligible=eligible,
        skipped_by_threshold=len(result.all_findings) - eligible,
    )
    targets = _targets(result, owner)
    matches = _matching(inventory, owner, targets)
    # Bracket patch reads for previews too: a dry run must not call stale anchors current.
    _current_snapshot(client, owner)
    if options.dry_run:
        out = Path(options.out_path) if options.out_path else Path(session_dir) / "threads.json"
        out.write_text(
            json.dumps(
                {
                    "provider": "github",
                    "ownership": owner.envelope(),
                    "comments": [asdict(c) for c in prepared],
                    "total": report.total,
                    "eligible": report.eligible,
                    "skippedByThreshold": report.skipped_by_threshold,
                },
                indent=2,
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        report.dry_run_path = str(out)
        return report
    stopped = False
    for comment in prepared:
        existing = [
            (family, item) for family, item, identity in matches if identity == comment.identity
        ]
        if existing:
            duplicate = len(existing) != 1
            report.results.extend(
                CommentResult(
                    comment.identity,
                    family,
                    "ambiguous" if duplicate else "skipped",
                    item["id"],
                    "multiple exact owned comments already exist; inspect before resuming"
                    if duplicate
                    else "",
                )
                for family, item in existing
            )
            stopped = stopped or duplicate
        elif stopped:
            report.results.append(
                CommentResult(
                    comment.identity,
                    comment.family,
                    "not-attempted",
                    detail="earlier write failed or is ambiguous",
                )
            )
        else:
            outcome = _post_comment(client, comment, owner)
            report.results.append(outcome)
            stopped = outcome.status in {"failed", "ambiguous"}
    try:
        _current_snapshot(client, owner)
    except (ValueError, RuntimeError) as err:
        report.partial_error = f"Partial/stale publication after writes: {err}"
    _write_report(report, session_dir, "publish")
    return report


def run_unpublish(
    result: PublishableResult,
    subject: dict,
    options: UnpublishOptions,
    *,
    session_dir: str,
    client: GitHubClient,
) -> PublicationReport:
    owner = _ownership(client, subject, session_dir, options.pr_override)
    # Establish target accessibility but deliberately do not require freshness/open.
    metadata_from_body(client.get(api_path(owner.pr)), owner.pr)
    inventory = _collections(client, owner)
    matches = _matching(inventory, owner, _targets(result, owner))
    report = PublicationReport(total=len(matches), eligible=len(matches))
    root = f"/repos/{owner.pr.repository.locator}"
    for family, item, identity in matches:
        if options.dry_run:
            report.results.append(CommentResult(identity, family, "planned", item["id"]))
            continue
        path = f"{root}/{'pulls' if family == 'review' else 'issues'}/comments/{item['id']}"
        try:
            client.delete(path)
            outcome = CommentResult(identity, family, "removed", item["id"])
        except GitHubError as err:
            outcome = CommentResult(
                identity, family, "absent" if err.status == 404 else "failed", item["id"], str(err)
            )
        report.results.append(outcome)
    if options.dry_run:
        out = Path(options.out_path) if options.out_path else Path(session_dir) / "unpublish.json"
        out.write_text(json.dumps(report.to_dict(), indent=2), encoding="utf-8")
        report.dry_run_path = str(out)
    else:
        _write_report(report, session_dir, "unpublish")
    return report
